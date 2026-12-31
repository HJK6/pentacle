"""Assistant lane admission and independent authority requests."""

import asyncio
import json

import pytest

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from assistant_lane_rulings import AssistantLaneRulings
from server import Server
from main import assemble_server
from sessions import Sessions
from main import assemble_sessions
from store import Store
from sessions import VerbError
from spawnctl import SpawnCtl

pytestmark = pytest.mark.usefixtures("ruling_spec_root")


def test_preflight_aggregates_before_any_advisor_or_provider_effect(tmp_path):
    from front_desk_ingress_replay import harness, HOST, DESK
    from _shared.specs_service import SpecsSubsystem

    async def go():
        async with harness(tmp_path) as h:
            root = tmp_path / "memory"
            path = root / "work/in_progress/fixture__ingress/spec.md"
            path.write_text(path.read_text() + '\n## Tracking\n- Operator request: missing quotation marks\n')
            h["server"].spawnctl = SpawnCtl(h["store"], h["sessions"], tmux=h["provider"],
                specs=SpecsSubsystem(memory_root=root, session_summaries=lambda: [], changed_callback=lambda _: None))
            result = await h["dispatch"]({"type": "spawn", "host": HOST, "session_name": "invalid-packet",
                "request_id": "invalid-packet", "spec_id": "spec_fixture__ingress", "role": "lead",
                "provider": "codex", "model": "unknown-model", "objective": "",
                "objective_supported": True, "parent_stream_id": DESK}, "desk")
            assert result["type"] == "spawn.error"
            assert result["error_code"] == "spawn_preflight_failed", result
            assert {e["field"] for e in result["errors"]} == {"model"}
            assert all(set(e) == {"code", "field", "correction"} for e in result["errors"])
            assert await h["store"].submit(lambda c: c.execute("SELECT count(*) FROM v2_assistant_lane_rulings").fetchone()[0]) == 0
            assert await h["store"].submit(lambda c: c.execute("SELECT count(*) FROM v2_outbound_notices WHERE kind='assistant_lane_ruling_request'").fetchone()[0]) == 0
            assert await h["store"].reservations(include_expired=True) == []
            assert h["provider"].pastes == [] and h["spawned"].calls == []
    asyncio.run(go())


def test_preflight_unreadable_spec_never_creates_degraded_packet(tmp_path, monkeypatch):
    from front_desk_ingress_replay import harness, HOST
    from _shared.spec_reader import SpecReader

    async def go():
        async with harness(tmp_path) as h:
            def unavailable(*args):
                raise ValueError("spec_changed")
            monkeypatch.setattr(SpecReader, "read", unavailable)
            result = await h["dispatch"]({"type": "spawn", "host": HOST, "session_name": "degraded",
                "request_id": "degraded", "spec_id": "spec_fixture__ingress", "role": "lead",
                "objective": "Implement the accepted intent"}, "desk")
            assert result["type"] == "spawn.error", result
            assert result["error_code"] == "spawn_preflight_failed"
            assert result["errors"][0]["code"] == "spec_unavailable"
            assert await h["store"].submit(lambda c: c.execute("SELECT count(*) FROM v2_assistant_lane_rulings").fetchone()[0]) == 0
            assert h["spawned"].calls == []
    asyncio.run(go())


@pytest.mark.parametrize("rule", ["composer_boundary", "last_top_level_heading", "first_1600"])
def test_preflight_packet_has_concrete_frozen_redacted_intent(tmp_path, monkeypatch, rule):
    import hashlib
    from front_desk_ingress_replay import harness, HOST
    from _shared.spec_reader import SpecReader

    async def go():
        async with harness(tmp_path) as h:
            path = tmp_path / "memory/work/in_progress/fixture__ingress/spec.md"
            text = path.read_text() + '\n## Tracking\n- Operator request (message 17): "Fix admission packets"\n'
            path.write_text(text)
            task = "# Actual commission\nImplement packet checks."
            baseline = "# Lead baseline\n" + "baseline instructions " * 100 + "\n"
            prompt = baseline + task if rule != "first_1600" else "Concrete plain task " * 150
            msg = {"type": "spawn", "host": HOST, "session_name": "packet", "request_id": "packet",
                   "idempotency_key": "packet", "spec_id": "spec_fixture__ingress", "role": "planner",
                   "provider": "codex", "model": "gpt-6.2-sol", "effort": "high",
                   "objective": "Implement preflight checks", "acceptance": "No malformed packet wakes the advisor",
                   "initial_prompt": prompt, "risks": "Caller supplied risk", "exclusions": "No policy rewrite"}
            if rule == "composer_boundary":
                msg["initial_prompt_baseline_end"] = len(baseline)
            priority = [{"rank": 1, "label": "first", "owner": None}]
            await h["store"].submit(lambda c: (c.execute("INSERT INTO v2_assistant_priorities VALUES(?,?,?)", (h["server"].assistant_composite.config.stream_id, 1, json.dumps(priority))), c.commit()))
            first = await h["dispatch"](msg, "desk")
            assert first["type"] == "spawn.pending_ruling", first
            rid = first["ruling_request_id"]
            row = await h["server"].lane_rulings._fetch(rid)
            stored = json.loads(row["intent_json"])
            packet = json.loads(stored["_ruling_packet"].split("\n", 1)[1])
            assert list(packet)[:3] == ["objective", "acceptance", "work_item"]
            assert packet["priorities"] == {"revision": 1, "items": priority}
            await h["store"].submit(lambda c: (c.execute("UPDATE v2_assistant_priorities SET revision=2,items_json=?", ("[]",)), c.commit()))
            assert packet["objective"] == msg["objective"]
            assert packet["acceptance"] == msg["acceptance"]
            assert packet["work_item"]["origin"] == "Fix admission packets"
            assert packet["work_item"]["agent_authored_goal"] == "Exercise ingress."
            assert packet["spec_content_sha256"] == hashlib.sha256(text.encode()).hexdigest()
            assert packet["brief"]["excerpt_rule"] == rule
            assert len(packet["brief"]["brief_excerpt"]) <= 1600
            assert packet["brief"]["brief_excerpt"].startswith("Concrete plain task" if rule == "first_1600" else "# Actual commission")
            assert stored["initial_prompt"] == prompt
            assert stored["risks"] == packet["brief"]["risks"]
            assert h["spawned"].calls == []
            before = await h["store"].submit(lambda c: c.execute(
                "SELECT body FROM v2_outbound_notices WHERE kind='assistant_lane_ruling_request'").fetchone()[0])
            path.unlink()
            def forbidden_read(*args):
                raise AssertionError("same-key retry reread a mutable spec")
            monkeypatch.setattr(SpecReader, "read", forbidden_read)
            again = await h["dispatch"]({**msg, "request_id": "new-transport"}, "desk")
            assert again["ruling_request_id"] == rid
            assert (await h["server"].lane_rulings._fetch(rid))["intent_json"] == row["intent_json"]
            assert await h["store"].submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_outbound_notices WHERE kind='assistant_lane_ruling_request' AND body=?", (before,)).fetchone()[0]) == 1
    asyncio.run(go())


@pytest.mark.parametrize("condition,code", [("missing", "spec_unresolved"), ("unavailable", "spec_unavailable"), ("absent", "spec_unavailable")])
def test_preflight_binding_prerequisite_is_reported_once(tmp_path, monkeypatch, condition, code):
    from front_desk_ingress_replay import harness, HOST
    from _shared.specs_service import SpecsSubsystem, SpecResolutionUnavailable

    async def go():
        async with harness(tmp_path) as h:
            specs = SpecsSubsystem(memory_root=tmp_path / "memory", session_summaries=lambda: [], changed_callback=lambda _: None)
            ctl = SpawnCtl(h["store"], h["sessions"], tmux=h["provider"], specs=None if condition == "absent" else specs)
            h["server"].spawnctl = ctl
            if condition == "unavailable":
                async def unavailable(*args):
                    raise SpecResolutionUnavailable("fixture unavailable")
                monkeypatch.setattr("spawnctl.spec_resolution_view", unavailable)
            result = await h["dispatch"]({"type": "spawn", "host": HOST, "session_name": "binding",
                "request_id": "binding", "spec_id": "spec_fixture__missing", "role": "lead",
                "objective": "Implement accepted work"}, "desk")
            assert result["error_code"] == "spawn_preflight_failed", result
            assert [e["code"] for e in result["errors"]] == [code]
            assert await h["store"].reservations(include_expired=True) == []
            assert await h["store"].submit(lambda c: c.execute("SELECT count(*) FROM v2_assistant_lane_rulings").fetchone()[0]) == 0
    asyncio.run(go())


def test_preflight_auth_failure_does_not_disclose_packet_fields(tmp_path):
    from front_desk_ingress_replay import harness, HOST

    async def go():
        async with harness(tmp_path) as h:
            result = await h["dispatch"]({"type": "spawn", "host": HOST, "session_name": "unauthorized",
                "request_id": "unauthorized", "spec_id": "spec_private__unknown", "objective": "",
                "_auth_context": {"token_verified": True}, "stream_token": "fake-credential"}, "stranger")
            assert result["type"].endswith(".error"), result
            assert "errors" not in result and "spec_private__unknown" not in json.dumps(result)
            assert await h["store"].submit(lambda c: c.execute("SELECT count(*) FROM v2_assistant_lane_rulings").fetchone()[0]) == 0
    asyncio.run(go())


def test_preflight_blob_packet_and_legacy_objective_retry_use_frozen_evidence(tmp_path):
    import hashlib
    from blobs import BlobStore
    from main import assemble_blobs
    from front_desk_ingress_replay import harness, HOST
    from _shared.specs_service import SpecsSubsystem

    async def go():
        async with harness(tmp_path) as h:
            blobs = assemble_blobs(str(tmp_path / "blobs"))
            await blobs.start()
            baseline = "# Baseline\n" + "Keep the complete contract. " * 100 + "\n"
            text = baseline + "# Task\nAcceptance: Exactly one advisory review\nSyntheticCredentialAbc123456789XYZ"
            sha = hashlib.sha256(text.encode()).hexdigest()
            path = blobs._path_for(sha)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            ctl = SpawnCtl(h["store"], h["sessions"], tmux=h["provider"], prompt_blobs=blobs,
                specs=SpecsSubsystem(memory_root=tmp_path / "memory", session_summaries=lambda: [], changed_callback=lambda _: None))
            h["server"].spawnctl = ctl
            msg = {"type": "spawn", "host": HOST, "session_name": "blob", "request_id": "blob",
                   "idempotency_key": "blob", "spec_id": "spec_fixture__ingress", "role": "planner",
                   "initial_prompt_blob_sha": sha, "initial_prompt_baseline_end": len(baseline)}
            result = await h["dispatch"](msg, "desk")
            assert result["type"] == "spawn.pending_ruling", result
            row = await h["server"].lane_rulings._fetch(result["ruling_request_id"])
            intent = json.loads(row["intent_json"])
            packet = json.loads(intent["_ruling_packet"].split("\n", 1)[1])
            assert packet["brief"]["excerpt_rule"] == "composer_boundary"
            assert packet["brief"]["brief_excerpt"].startswith("# Task")
            assert "Exactly one advisory review" in packet["acceptance"]
            assert "SyntheticCredentialAbc123456789XYZ" not in intent["_ruling_packet"]
            assert "[redacted]" in intent["_ruling_packet"]
            assert "initial_prompt" not in intent and intent["initial_prompt_blob_sha"] == sha
            assert intent["objective_source"] == "derived"
            path.unlink()
            (tmp_path / "memory/work/in_progress/fixture__ingress/spec.md").unlink()
            retry = await h["dispatch"]({**msg, "request_id": "new-transport"}, "desk")
            assert retry["ruling_request_id"] == result["ruling_request_id"], retry
            assert (await h["server"].lane_rulings._fetch(result["ruling_request_id"]))["intent_json"] == row["intent_json"]
    asyncio.run(go())


@pytest.mark.parametrize("objective", ["", None, "omitted"])
def test_preflight_explicit_objective_cannot_be_erased_by_retry(tmp_path, objective):
    from front_desk_ingress_replay import harness, HOST, DESK

    async def go():
        async with harness(tmp_path) as h:
            msg = {"type": "spawn", "host": HOST, "session_name": "explicit", "request_id": "explicit",
                   "idempotency_key": "explicit", "spec_id": "spec_fixture__ingress", "role": "lead",
                   "parent_stream_id": DESK, "objective_supported": True, "objective": "Implement original task"}
            first = await h["dispatch"](msg, "desk")
            assert first["type"] == "spawn.pending_ruling", first
            retry = {**msg, "request_id": "retry", "objective": objective}
            if objective == "omitted":
                retry.pop("objective")
            result = await h["dispatch"](retry, "desk")
            assert result["type"] == "spawn.error", result
            assert result["error_code"] == "assistant_ruling_intent_changed"
            assert await h["store"].submit(lambda c: c.execute("SELECT count(*) FROM v2_assistant_lane_rulings").fetchone()[0]) == 1
            assert h["spawned"].calls == []
    asyncio.run(go())


ROOT = "fixture-root:primary"
ADVISOR = "fixture-advisor:astra"


class RecordingSpawn:
    def __init__(self):
        self.calls = []

    async def spawn(self, msg, host):
        self.calls.append((msg, host))
        return {"type": "spawn.ok", "stream_id": f"{host}:created"}


class PaneTmux:
    def __init__(self):
        self.live = set()
        self.created = 0

    async def has_session(self, name):
        return name in self.live

    async def new_session(self, name, _command, cwd=None, env=None):
        self.live.add(name)
        self.created += 1

    async def capture(self, _name):
        return "READY"

    async def pane_pid(self, _name):
        return "1234"

    async def session_state(self, name):
        return "alive" if name in self.live else "gone"

    async def kill_session(self, name):
        self.live.discard(name)


def test_assistant_lead_spawn_waits_for_independent_ruling_before_spawning():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            advisor = await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            sessions = assemble_sessions(store, tmux=None, local_host="fixture-chat")
            spawned = RecordingSpawn()
            server = assemble_server(store=store, sessions=sessions, spawnctl=spawned, local_host="fixture-chat")
            server.assistant_composite = AssistantComposite(store, config=config)
            reply = await server._on_spawn({
                "type": "spawn", "spec_id": "spec_demo__linked", "host": "fixture-chat", "session_name": "new-lead",
                "role": "lead", "request_id": "first-lead", "idempotency_key": "first-lead",
                "objective": "Implement an approved lane",
                "_auth_context": {"token_verified": True, "stream_id": ROOT,
                                  "session_generation": root["session_generation"]},
            })
            assert reply["type"] == "spawn.pending_ruling"
            assert reply["ruling_request_id"]
            assert spawned.calls == []
            assert await store.fetch_session("fixture-chat", "new-lead") is None
            assert advisor["session_generation"]
        finally:
            store.stop()

    asyncio.run(go())


def test_two_requests_are_independent_and_wrong_generation_cannot_rule():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            advisor = await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            sessions = assemble_sessions(store, tmux=None, local_host="fixture-chat")
            spawned = RecordingSpawn()
            server = assemble_server(store=store, sessions=sessions, spawnctl=spawned, local_host="fixture-chat")
            server.assistant_composite = AssistantComposite(store, config=config)

            def request(name):
                return {"type": "spawn", "spec_id": "spec_demo__linked", "host": "fixture-chat", "session_name": name,
                        "role": "lead", "request_id": name, "idempotency_key": name,
                        "objective": "Implement an approved lane",
                        "_auth_context": {"token_verified": True, "stream_id": ROOT,
                                          "session_generation": root["session_generation"]}}

            one, two = await asyncio.gather(server._on_spawn(request("one")), server._on_spawn(request("two")))
            assert one["ruling_request_id"] != two["ruling_request_id"]
            assert spawned.calls == []
            with pytest.raises(VerbError, match="assistant_ruling_authority_unverified"):
                await server._on_assistant_ruling({
                    "ruling_request_id": one["ruling_request_id"], "request_id": "forged",
                    "ruling": "approve", "_auth_context": {"token_verified": True,
                    "stream_id": ADVISOR, "session_generation": "retired"},
                })
            approved = await server._on_assistant_ruling({
                "ruling_request_id": one["ruling_request_id"], "request_id": "approve-one",
                "ruling": "approve", "_auth_context": {"token_verified": True,
                "stream_id": ADVISOR, "session_generation": advisor["session_generation"]},
            })
            assert approved["type"] == "assistant.ruling.ok"
            assert len(spawned.calls) == 1 and spawned.calls[0][0]["session_name"] == "one"
            denied = await server._on_assistant_ruling({
                "ruling_request_id": two["ruling_request_id"], "request_id": "deny-two",
                "ruling": "deny", "reason": "Poor acceptance",
                "_auth_context": {"token_verified": True,
                "stream_id": ADVISOR, "session_generation": advisor["session_generation"]},
            })
            assert denied["state"] == "denied"
            assert len(spawned.calls) == 1
            with pytest.raises(VerbError, match="assistant_ruling_conflict"):
                await server._on_assistant_ruling({
                    "ruling_request_id": two["ruling_request_id"], "request_id": "deny-two",
                    "ruling": "approve", "_auth_context": {"token_verified": True,
                    "stream_id": ADVISOR, "session_generation": advisor["session_generation"]},
                })
        finally:
            store.stop()

    asyncio.run(go())


def test_explicit_disable_beats_env_and_releases_pending_once():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            spawned = RecordingSpawn()
            server = assemble_server(store=store, sessions=assemble_sessions(store, tmux=None, local_host="fixture-chat"),
                            spawnctl=spawned, local_host="fixture-chat")
            server.assistant_composite = AssistantComposite(store, config=config)
            auth = {"token_verified": True, "stream_id": ROOT,
                    "session_generation": root["session_generation"]}
            pending = await server._on_spawn({"type": "spawn", "spec_id": "spec_demo__linked", "role": "lead", "session_name": "held",
                "request_id": "held", "idempotency_key": "held", "objective": "Implement lane",
                "_auth_context": auth})
            assert pending["type"] == "spawn.pending_ruling"
            disabled = await server._on_assistant_authority({
                "action": "set", "value": "disabled", "_auth_context": auth,
            })
            assert disabled["state"] == "disabled" and disabled["source"] == "kv"
            assert len(spawned.calls) == 1
            assert (await server.lane_rulings._fetch(pending["ruling_request_id"]))["state"] == "done"
            second = await server._on_spawn({"type": "spawn", "spec_id": "spec_demo__linked", "role": "lead", "session_name": "immediate",
                "request_id": "immediate", "idempotency_key": "immediate", "objective": "Implement lane",
                "_auth_context": auth})
            assert second["type"] == "spawn.ok"
            assert len(spawned.calls) == 2
        finally:
            store.stop()

    asyncio.run(go())


def test_dead_advisor_proceeds_unruled_and_mirrors_once():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_dead")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            spawned = RecordingSpawn()
            server = assemble_server(store=store, sessions=assemble_sessions(store, tmux=None, local_host="fixture-chat"),
                            spawnctl=spawned, local_host="fixture-chat")
            composite = AssistantComposite(store, config=config)
            server.assistant_composite = composite
            await composite.ensure_projection()
            msg = {"type": "spawn", "spec_id": "spec_demo__linked", "role": "lead", "session_name": "unruled",
                   "request_id": "unruled", "idempotency_key": "unruled", "objective": "Implement lane",
                   "_auth_context": {"token_verified": True, "stream_id": ROOT,
                                     "session_generation": root["session_generation"]}}
            first = await server._on_spawn(msg)
            assert first["type"] == "spawn.pending_ruling"
            retry = await server._on_spawn(msg)
            assert retry["ruling_request_id"] == first["ruling_request_id"]
            await server.lane_rulings.tick()
            assert (await server.lane_rulings._fetch(first["ruling_request_id"]))["state"] == "pending"
            assert spawned.calls == [] and len(await _loss_notices(store)) == 1
            events = await store.fetch_session_event_tail("fixture-chat:assistant", limit=20)
            assert all("admitted unruled" not in str(e.get("text") or "") for e in events)
        finally:
            store.stop()

    asyncio.run(go())


def test_lead_owned_worker_is_never_held():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            lead = await store.open_session("fixture-lead", "owned", provider="codex", parent_stream_id=ROOT)
            await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            spawned = RecordingSpawn()
            server = assemble_server(store=store, sessions=assemble_sessions(store, tmux=None, local_host="fixture-chat"),
                            spawnctl=spawned, local_host="fixture-chat")
            server.assistant_composite = AssistantComposite(store, config=config)
            reply = await server._on_spawn({
                "type": "spawn", "role": "qa", "session_name": "worker", "request_id": "worker",
                "idempotency_key": "worker", "objective": "Review implementation",
                "parent_stream_id": "fixture-lead:owned",
                "_auth_context": {"token_verified": True, "stream_id": "fixture-lead:owned",
                                  "session_generation": lead["session_generation"]},
            })
            assert reply["type"] == "spawn.ok" and len(spawned.calls) == 1
        finally:
            store.stop()

    asyncio.run(go())


def test_reported_owned_lane_close_waits_and_deny_keeps_it_open():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            advisor = await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            lane = await store.open_session("fixture-chat", "lead", provider="codex", role="lead",
                                            parent_stream_id=ROOT, pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            sessions = assemble_sessions(store, tmux=None, local_host="fixture-chat")
            server = assemble_server(store=store, sessions=sessions, local_host="fixture-chat")
            server.assistant_composite = AssistantComposite(store, config=config)
            await server.lane_rulings._record_ownership({
                "requester_stream_id": ROOT, "requester_generation": root["session_generation"],
                "ruling_request_id": "admitted-lane",
            }, "fixture-chat:lead", lane["session_generation"])
            async def terminal_report(*_args, **_kwargs):
                return {"report_id": "terminal-lane", "summary": "Implemented and QA accepted",
                        "qa_verdict": "accept", "next_action": "close"}
            store.find_report = terminal_report
            closed = []
            async def close(*args, **kwargs):
                closed.append((args, kwargs))
                return {"already_closed": False, "session": lane, "reap_status": "done"}
            sessions.close = close
            auth = {"token_verified": True, "stream_id": ROOT,
                    "session_generation": root["session_generation"]}
            first = await server._on_close({"type": "close", "host": "fixture-chat",
                "session_name": "lead", "request_id": "close-first", "_auth_context": auth})
            assert first["type"] == "close.pending_ruling" and closed == []
            close_intent = json.loads((await server.lane_rulings._fetch(first["ruling_request_id"]))["intent_json"])
            assert len(close_intent["_ruling_report"]["digest"]) == 64
            notice = await store.submit(lambda conn: conn.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id=?",
                ("assistant-lane-ruling:" + first["ruling_request_id"],)).fetchone()[0])
            assert close_intent["_ruling_report"]["digest"] in notice
            deny = await server._on_assistant_ruling({"request_id": "deny-close",
                "ruling_request_id": first["ruling_request_id"], "ruling": "deny",
                "reason": "Residual gap", "_auth_context": {"token_verified": True,
                    "stream_id": ADVISOR, "session_generation": advisor["session_generation"]}})
            assert deny["state"] == "denied" and closed == []
            second = await server._on_close({"type": "close", "host": "fixture-chat",
                "session_name": "lead", "request_id": "close-second", "_auth_context": auth})
            assert second["type"] == "close.pending_ruling"
            approve = await server._on_assistant_ruling({"request_id": "approve-close",
                "ruling_request_id": second["ruling_request_id"], "ruling": "approve",
                "_auth_context": {"token_verified": True,
                    "stream_id": ADVISOR, "session_generation": advisor["session_generation"]}})
            assert approve["state"] == "done" and len(closed) == 1
        finally:
            store.stop()

    asyncio.run(go())


def test_retry_with_new_rpc_id_reuses_one_pending_intent_and_notice():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            spawned = RecordingSpawn()
            server = assemble_server(store=store, sessions=assemble_sessions(store, tmux=None, local_host="fixture-chat"),
                            spawnctl=spawned, local_host="fixture-chat")
            server.assistant_composite = AssistantComposite(store, config=config)
            base = {"type": "spawn", "spec_id": "spec_demo__linked", "role": "lead", "idempotency_key": "stable-key",
                    "objective": "Ship this lane", "_auth_context": {"token_verified": True,
                    "stream_id": ROOT, "session_generation": root["session_generation"]}}
            first = await server._on_spawn({**base, "request_id": "rpc-one"})
            second = await server._on_spawn({**base, "request_id": "rpc-two"})
            assert first["ruling_request_id"] == second["ruling_request_id"]
            assert first["stream_id"] == second["stream_id"]
            assert spawned.calls == []
            await server.lane_rulings.tick()
            notices = await store.submit(lambda conn: conn.execute(
                "SELECT count(*) FROM v2_outbound_notices WHERE kind='assistant_lane_ruling_request'"
            ).fetchone()[0])
            assert notices == 1
        finally:
            store.stop()
    asyncio.run(go())


def test_deadline_wins_over_late_ruling_and_audits_refusal():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            advisor = await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            spawned = RecordingSpawn()
            server = assemble_server(store=store, sessions=assemble_sessions(store, tmux=None, local_host="fixture-chat"),
                            spawnctl=spawned, local_host="fixture-chat")
            composite = AssistantComposite(store, config=config)
            server.assistant_composite = composite
            await composite.ensure_projection()
            first = await server._on_spawn({"type": "spawn", "spec_id": "spec_demo__linked", "role": "lead", "request_id": "deadline",
                "idempotency_key": "deadline", "objective": "Ship lane", "_auth_context": {
                "token_verified": True, "stream_id": ROOT,
                "session_generation": root["session_generation"]}})
            rid = first["ruling_request_id"]
            await store.submit(lambda conn: conn.execute(
                "UPDATE v2_assistant_lane_rulings SET deadline=0 WHERE ruling_request_id=?", (rid,)))
            await server.lane_rulings.tick()
            assert spawned.calls == []
            assert (await server.lane_rulings._fetch(rid))["state"] == "pending"
            await server._on_assistant_ruling({"request_id": "late", "ruling_request_id": rid,
                "ruling": "approve", "_auth_context": {"token_verified": True,
                "stream_id": ADVISOR, "session_generation": advisor["session_generation"]}})
            await server.lane_rulings.tick()
            assert len(spawned.calls) == 1
            overdue = await store.submit(lambda conn: conn.execute(
                "SELECT count(*) FROM v2_outbound_notices WHERE notice_id=?",
                ("assistant-lane-ruling-overdue:" + rid,)).fetchone()[0])
            assert overdue == 1
        finally:
            store.stop()
    asyncio.run(go())


def test_approved_spawn_waits_for_independent_host_freeze_then_creates_one_pane(tmp_path, monkeypatch):
    from test_spec_binding_provenance import _write_spec, _stale_catalog
    root_path = tmp_path / "memory"
    _write_spec(root_path / "work" / "in_progress" / "demo__linked", "spec_demo__linked")
    catalog = _stale_catalog(root_path, monkeypatch)
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            advisor = await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            tmux = PaneTmux()
            sessions = assemble_sessions(store, tmux=tmux, local_host="fixture-chat")
            ctl = SpawnCtl(store, sessions, tmux=tmux, specs=catalog)

            async def linked(_msg, _binding):  # item (1) is covered by its own ruling and spawn tests
                return None
            ctl._work_link_refusal = linked
            server = assemble_server(store=store, sessions=sessions, spawnctl=ctl, local_host="fixture-chat")
            server.assistant_composite = AssistantComposite(store, config=config)
            pending = await server._on_spawn({"type": "spawn", "spec_id": "spec_demo__linked", "role": "lead", "host": "fixture-chat",
                "session_name": "freeze-lane", "request_id": "freeze-lane", "idempotency_key": "freeze-lane",
                "objective": "Ship lane", "command": "stub", "_auth_context": {"token_verified": True,
                "stream_id": ROOT, "session_generation": root["session_generation"]}})
            assert pending["type"] == "spawn.pending_ruling" and tmux.created == 0
            await ctl.set_spawn_freeze("fixture-chat", reason="deploy")
            approved = await server._on_assistant_ruling({"request_id": "approve-frozen",
                "ruling_request_id": pending["ruling_request_id"], "ruling": "approve",
                "_auth_context": {"token_verified": True, "stream_id": ADVISOR,
                "session_generation": advisor["session_generation"]}})
            assert approved["state"] == "approved" and tmux.created == 0
            assert await store.get_spawn_admission_hold("fixture-chat") is not None
            await server._on_spawn_unfreeze({"host": "fixture-chat"})
            assert tmux.created == 1
            assert (await server.lane_rulings._fetch(pending["ruling_request_id"]))["state"] == "done"
            await server.lane_rulings.tick()
            assert tmux.created == 1
        finally:
            store.stop()
    asyncio.run(go())


def test_revise_is_terminal_and_new_attempt_links_without_auto_spawning():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            advisor = await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            spawned = RecordingSpawn()
            server = assemble_server(store=store, sessions=assemble_sessions(store, tmux=None, local_host="fixture-chat"),
                            spawnctl=spawned, local_host="fixture-chat")
            server.assistant_composite = AssistantComposite(store, config=config)
            auth = {"token_verified": True, "stream_id": ROOT,
                    "session_generation": root["session_generation"]}
            base = {"type": "spawn", "spec_id": "spec_demo__linked", "role": "lead", "session_name": "revised-lane",
                    "objective": "Ship lane", "_auth_context": auth}
            first = await server._on_spawn({**base, "request_id": "old", "idempotency_key": "old"})
            revise = await server._on_assistant_ruling({"request_id": "revise-old",
                "ruling_request_id": first["ruling_request_id"], "ruling": "revise",
                "reason": "Add acceptance criteria", "_auth_context": {"token_verified": True,
                "stream_id": ADVISOR, "session_generation": advisor["session_generation"]}})
            assert revise["state"] == "revised" and spawned.calls == []
            same = await server._on_spawn({**base, "request_id": "old", "idempotency_key": "old"})
            assert same["state"] == "revised"
            second = await server._on_spawn({**base, "request_id": "new", "idempotency_key": "new",
                "objective": "Ship lane with acceptance criteria"})
            assert second["type"] == "spawn.pending_ruling"
            record = await server.lane_rulings._fetch(second["ruling_request_id"])
            assert record["linked_from"] == first["ruling_request_id"]
            assert spawned.calls == []
        finally:
            store.stop()
    asyncio.run(go())


def test_direct_primary_composite_admission_keeps_original_dispatch_and_version():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            advisor = await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            server = assemble_server(store=store, sessions=assemble_sessions(store, tmux=None, local_host="fixture-chat"),
                            local_host="fixture-chat")
            composite = AssistantComposite(store, config=config)
            server.assistant_composite = composite
            await composite.ensure_projection()
            route = await store.admit_assistant_composite_input(
                stream_id="fixture-chat:assistant", input_identity="operator-input",
                input_request_id="operator-input", body="Open a lane", attachments=[],
                reply_to_message_id=None, reply_to_question_id=None,
                actor_stream_id="operator:fixture")
            await store.update_assistant_composite_route(
                route["route_id"], routing_state="resolved", delivery_state="landed",
                dispatch_id="direct-dispatch", route_target=ROOT,
                route_target_generation=root["session_generation"], route_payload={
                    "schema_version": "assistant-router/v1", "disposition": "lane",
                    "lane_id": None, "depends_on_message_id": None, "reason": "fixture"})
            admission = {"operation": "lane.admit", "request_id": "direct-admit",
                "composite_stream_id": "fixture-chat:assistant", "dispatch_id": "direct-dispatch",
                "payload": {"mode": "new", "subject": "Ship lane",
                            "request_message_id": "operator-input"},
                "_auth_context": {"token_verified": True, "stream_id": ROOT,
                                  "session_generation": root["session_generation"]}}
            pending = await server._on_assistant_operation(admission)
            assert pending["type"] == "assistant.operation.pending_ruling"
            assert await store.get_assistant_composite_lane(
                stream_id="fixture-chat:assistant", lane_id=pending["lane_id"]) is None
            row = await server.lane_rulings._fetch(pending["ruling_request_id"])
            assert row["intent_digest"] and row["action"] == "composite_admit"
            approved = await server._on_assistant_ruling({"request_id": "approve-composite",
                "ruling_request_id": pending["ruling_request_id"], "ruling": "approve",
                "_auth_context": {"token_verified": True, "stream_id": ADVISOR,
                                  "session_generation": advisor["session_generation"]}})
            assert approved["state"] == "done"
            lane = await store.get_assistant_composite_lane(
                stream_id="fixture-chat:assistant", lane_id=pending["lane_id"])
            assert lane is not None and lane["version"] == 1
            assert row["requester_stream_id"] == ROOT
            assert row["authority_stream_id"] == ADVISOR
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("authority", ["disabled", "", ROOT])
def test_owned_lane_close_preserves_ordinary_path_when_rulings_bypassed(authority):
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            lane = await store.open_session("fixture-chat", "lead", provider="codex", role="lead",
                                            parent_stream_id=ROOT, pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
            })
            sessions = assemble_sessions(store, tmux=None, local_host="fixture-chat")
            server = assemble_server(store=store, sessions=sessions, local_host="fixture-chat")
            server.assistant_composite = AssistantComposite(store, config=config)
            await server.lane_rulings._record_ownership({
                "requester_stream_id": ROOT, "requester_generation": root["session_generation"],
                "ruling_request_id": "admitted-lane",
            }, "fixture-chat:lead", lane["session_generation"])
            await store.put("assistant.authority.stream_id", authority)
            async def no_report(*_args, **_kwargs):
                return None
            store.find_report = no_report
            called = []
            async def close(*_args, **_kwargs):
                called.append(True)
                return {"already_closed": False, "session": lane, "reap_status": "done"}
            sessions.close = close
            reply = await server._on_close({"type": "close", "host": "fixture-chat",
                "session_name": "lead", "request_id": "bypass-close", "_auth_context": {
                "token_verified": True, "stream_id": ROOT,
                "session_generation": root["session_generation"]}})
            assert reply["type"] == "close.ok" and called == [True]
        finally:
            store.stop()
    asyncio.run(go())


def test_disable_racing_an_admission_cannot_leave_pending_ruling():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            spawned = RecordingSpawn()
            server = assemble_server(store=store, sessions=assemble_sessions(store, tmux=None, local_host="fixture-chat"),
                            spawnctl=spawned, local_host="fixture-chat")
            server.assistant_composite = AssistantComposite(store, config=config)
            entered = asyncio.Event()
            release = asyncio.Event()
            create = server.lane_rulings._create
            async def paused_create(**kwargs):
                entered.set()
                await release.wait()
                return await create(**kwargs)
            server.lane_rulings._create = paused_create
            auth = {"token_verified": True, "stream_id": ROOT,
                    "session_generation": root["session_generation"]}
            task = asyncio.create_task(server._on_spawn({"type": "spawn", "spec_id": "spec_demo__linked", "role": "lead",
                "session_name": "racing", "request_id": "racing", "idempotency_key": "racing",
                "objective": "Ship lane", "_auth_context": auth}))
            await entered.wait()
            disabled = await server._on_assistant_authority({
                "action": "set", "value": "disabled", "_auth_context": auth})
            assert disabled["state"] == "disabled"
            release.set()
            response = await task
            assert response["type"] == "spawn.ok" and len(spawned.calls) == 1
            pending = await store.submit(lambda conn: conn.execute(
                "SELECT count(*) FROM v2_assistant_lane_rulings WHERE state='pending'").fetchone()[0])
            assert pending == 0
        finally:
            store.stop()
    asyncio.run(go())


def test_moved_composite_close_version_remains_open_with_explicit_receipt():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            server = assemble_server(store=store, sessions=assemble_sessions(store, tmux=None, local_host="fixture-chat"),
                            local_host="fixture-chat")
            composite = AssistantComposite(store, config=config)
            server.assistant_composite = composite
            request = await server.lane_rulings._create(
                action="composite_close", key="composite_close:moved",
                intent={"operation": "lane.close", "request_id": "moved", "lane_id": "lane-moved",
                        "expected_lane_version": 3}, requester=ROOT,
                requester_generation=root["session_generation"],
                binding=await server.lane_rulings.binding(), target="lane-moved",
                target_generation="")
            rid = request["ruling_request_id"]
            await store.submit(lambda conn: conn.execute(
                "UPDATE v2_assistant_lane_rulings SET state='approved',ruling='approve' WHERE ruling_request_id=?",
                (rid,)))
            async def moved(*_args, **_kwargs):
                raise ValueError("assistant_lane_version_conflict")
            composite.operation = moved
            await server.lane_rulings._release(request)
            record = await server.lane_rulings._fetch(rid)
            assert record["state"] == "approved_but_not_closed"
            assert "assistant_lane_version_conflict" in record["outcome_json"]
        finally:
            store.stop()
    asyncio.run(go())


def test_spawn_notice_carries_resolved_objective_and_acceptance_beyond_excerpt():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root = await store.open_session("fixture-root", "primary", provider="codex")
            advisor = await store.open_session("fixture-advisor", "astra", provider="codex", pane_status="pane_alive")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            server = assemble_server(store=store, sessions=assemble_sessions(store, tmux=None, local_host="fixture-chat"),
                            spawnctl=RecordingSpawn(), local_host="fixture-chat")
            server.assistant_composite = AssistantComposite(store, config=config)
            prompt = "Build a new lane.\n" + ("Context.\n" * 300) + "## Acceptance\n- Verified release proof\n"
            pending = await server._on_spawn({"type": "spawn", "spec_id": "spec_demo__linked", "role": "lead",
                "session_name": "notice-context", "request_id": "notice-context",
                "idempotency_key": "notice-context", "initial_prompt": prompt,
                "_auth_context": {"token_verified": True, "stream_id": ROOT,
                                  "session_generation": root["session_generation"]}})
            notice = await store.submit(lambda conn: conn.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id=?",
                ("assistant-lane-ruling:" + pending["ruling_request_id"] + ":" + advisor["session_generation"],)).fetchone()[0])
            detail = json.loads(notice.split("\n", 1)[1])
            assert detail["brief"]["objective"]
            assert "Verified release proof" in detail["brief"]["acceptance"]
        finally:
            store.stop()
    asyncio.run(go())


# -- truthful unruled wording and the authority-loss notice ------------------ #


class BlockedSpawn(RecordingSpawn):
    """The release is refused after the request went unruled; no seat launches."""

    async def spawn(self, msg, host):
        self.calls.append((msg, host))
        raise VerbError("spec_unresolved", "spec-id fixture unresolved")


async def _rulings_rig(store, *, advisor_pane="pane_alive", spawnctl=None, authority=ADVISOR):
    root = await store.open_session("fixture-root", "primary", provider="codex")
    advisor = await store.open_session("fixture-advisor", "astra", provider="codex", pane_status=advisor_pane)
    env = {
        "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
        "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": ROOT,
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": root["session_generation"],
    }
    if authority:
        env["PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID"] = authority
    spawned = spawnctl or RecordingSpawn()
    server = assemble_server(store=store, sessions=assemble_sessions(store, tmux=None, local_host="fixture-chat"),
                    spawnctl=spawned, local_host="fixture-chat")
    composite = AssistantComposite(store, config=AssistantCompositeConfig.from_env(env))
    server.assistant_composite = composite
    await composite.ensure_projection()
    return root, advisor, server, spawned


def _spawn_msg(root, key):
    return {"type": "spawn", "spec_id": "spec_demo__linked", "role": "lead", "session_name": key, "request_id": key,
            "idempotency_key": key, "objective": "Implement lane", "command": "stub",
            "_auth_context": {"token_verified": True, "stream_id": ROOT,
                              "session_generation": root["session_generation"]}}


async def _chat_lines(store):
    return [str(e.get("text") or "") for e in await store.fetch_session_event_tail("fixture-chat:assistant", limit=50)
            if "Astra unavailable" in str(e.get("text") or "")]


async def _loss_notices(store):
    return await store.submit(lambda conn: [dict(r) for r in conn.execute(
        "SELECT notice_id, kind, recipient_stream_id, body, metadata FROM v2_outbound_notices "
        "WHERE notice_id LIKE 'assistant-authority-lost:%' ORDER BY rowid")])


async def _set_seat(store, name, **fields):
    def op(conn):
        for column, value in fields.items():
            conn.execute(f"UPDATE sessions SET {column}=? WHERE host='fixture-advisor' AND session_name=?",
                         (value, name))
        conn.commit()
    await store.submit(op)


@pytest.mark.parametrize("loss", [{"pane_status": "pane_dead"}, {"status": "closed"}])
def test_pending_rulings_expire_on_authority_loss_without_waiting_for_deadline(loss):
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, advisor, server, spawned = await _rulings_rig(store)
            requests = [await server._on_spawn(_spawn_msg(root, key)) for key in ("pending-one", "pending-two")]
            replacement = await store.open_session("fixture-advisor", "second", provider="codex", pane_status="pane_alive")
            await server.lane_rulings.configure("fixture-advisor:second", actor_stream_id=ROOT,
                                                 actor_generation=root["session_generation"], brief_file=__file__)
            for reply in requests:
                row = await server.lane_rulings._fetch(reply["ruling_request_id"])
                assert row["authority_generation"] == replacement["session_generation"]
            await _set_seat(store, "second", **loss)
            await server.lane_rulings.tick()
            await server.lane_rulings.tick()
            for reply in requests:
                assert (await server.lane_rulings._fetch(reply["ruling_request_id"]))["state"] == "pending"
            assert spawned.calls == [] and len(await _loss_notices(store)) == 1
            assert await _chat_lines(store) == []
        finally:
            store.stop()
    asyncio.run(go())


def test_unruled_release_that_is_blocked_is_not_reported_as_proceeded():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, _advisor, server, spawned = await _rulings_rig(
                store, advisor_pane="pane_dead", spawnctl=BlockedSpawn())
            reply = await server._on_spawn(_spawn_msg(root, "blocked"))
            assert reply["type"] == "spawn.pending_ruling" and spawned.calls == []
            await server.lane_rulings.configure("disabled", actor_stream_id=ROOT,
                                                 actor_generation=root["session_generation"])
            assert len(spawned.calls) == 1
            lines = await _chat_lines(store)
            assert len(lines) == 1
            assert "not released, blocked (spec_unresolved)" in lines[0]
            assert "proceeded" not in lines[0] and "admitted" not in lines[0]
            assert ": spawn " in lines[0]
            assert f"({reply['ruling_request_id']}; authority_disabled)" in lines[0]
            await server.lane_rulings.tick()
            assert len(await _chat_lines(store)) == 1
        finally:
            store.stop()
    asyncio.run(go())


def test_unruled_release_that_is_admitted_says_admitted_once():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, _advisor, server, spawned = await _rulings_rig(store, advisor_pane="pane_dead")
            reply = await server._on_spawn(_spawn_msg(root, "admitted"))
            assert reply["type"] == "spawn.pending_ruling" and spawned.calls == []
            await server.lane_rulings.configure("disabled", actor_stream_id=ROOT,
                                                 actor_generation=root["session_generation"])
            await server.lane_rulings.tick()
            assert len(spawned.calls) == 1
            lines = await _chat_lines(store)
            assert len(lines) == 1 and "admitted unruled: spawn " in lines[0]
            assert "blocked" not in lines[0] and "proceeded" not in lines[0]
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("spawnctl,expected", [
    (RecordingSpawn, "admitted unruled: spawn "),
    (BlockedSpawn, "not released, blocked (spec_unresolved): spawn "),
])
def test_deadline_notice_states_the_release_outcome(spawnctl, expected):
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, _advisor, server, spawned = await _rulings_rig(store, spawnctl=spawnctl())
            first = await server._on_spawn(_spawn_msg(root, "deadline"))
            rid = first["ruling_request_id"]
            await store.submit(lambda conn: conn.execute(
                "UPDATE v2_assistant_lane_rulings SET deadline=0 WHERE ruling_request_id=?", (rid,)))
            await server.lane_rulings.tick()
            await server.lane_rulings.tick()
            assert spawned.calls == []
            assert (await server.lane_rulings._fetch(rid))["state"] == "pending"
            body = await store.submit(lambda conn: conn.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id=?",
                ("assistant-lane-ruling-overdue:" + rid,)).fetchone())
            assert body is not None and "request still pending; nothing was started" in body[0]
            assert await _chat_lines(store) == []
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("outcome,expected", [
    ({"error": "target_generation_changed"}, "not released, blocked (target_generation_changed)"),
    ({"error": "boom: it broke", "error_code": "spawn_refused"}, "not released, blocked (spawn_refused)"),
    ({"error": "boom: it broke"}, "not released, blocked (release_failed)"),
])
def test_blocked_outcome_names_the_persisted_code(outcome, expected):
    from assistant_lane_rulings import AssistantLaneRulings
    request = {"state": "approved_but_not_closed", "outcome_json": json.dumps(outcome)}
    assert AssistantLaneRulings._unruled_outcome(request) == expected


def test_authority_loss_notice_and_its_record_commit_together(monkeypatch):
    """A failure between the notice and its epoch must not hide the next loss."""
    import assistant_lane_rulings as module
    real = module.coalesce_notice_conn
    def insert_then_crash(conn, notice, report=None):
        real(conn, notice, report)
        raise RuntimeError("crash after enqueue")
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            _root, _advisor, server, _spawned = await _rulings_rig(store)
            await _set_seat(store, "astra", pane_status="pane_dead")
            monkeypatch.setattr(module, "coalesce_notice_conn", insert_then_crash)
            await server.lane_rulings.tick()
            assert await _loss_notices(store) == []
            monkeypatch.setattr(module, "coalesce_notice_conn", real)
            await server.lane_rulings.tick()
            assert len(await _loss_notices(store)) == 1
            await _set_seat(store, "astra", pane_status="pane_alive")
            await server.lane_rulings.tick()
            await _set_seat(store, "astra", pane_status="pane_dead")
            await server.lane_rulings.tick()
            assert len({n["notice_id"] for n in await _loss_notices(store)}) == 2
        finally:
            store.stop()
    asyncio.run(go())


def test_authority_loss_tells_the_front_desk_once_and_rearms_after_recovery():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, advisor, server, spawned = await _rulings_rig(store)
            await server.lane_rulings.tick()
            assert await _loss_notices(store) == []
            # The authority's pane dies with no spawn pending.
            await _set_seat(store, "astra", pane_status="pane_dead")
            for _ in range(3):
                await server.lane_rulings.tick()
            notices = await _loss_notices(store)
            assert len(notices) == 1 and spawned.calls == []
            notice = notices[0]
            assert notice["recipient_stream_id"] == ROOT
            assert notice["kind"] == "assistant_lane_ruling_result"
            assert json.loads(notice["metadata"])["authority_generation"] == root["session_generation"]
            payload = json.loads(notice["body"].split("] ", 1)[1])
            assert payload["event"] == "authority_unavailable" and payload["evidence"] == "pane_dead"
            assert payload["authority"] == ADVISOR and payload["generation"] == advisor["session_generation"]
            # A daemon restart during the same unavailability does not repeat it.
            from assistant_lane_rulings import AssistantLaneRulings
            restarted = AssistantLaneRulings(server)
            await restarted.tick()
            assert len(await _loss_notices(store)) == 1
            # Verified recovery rearms; the next loss is told again.
            await _set_seat(store, "astra", pane_status="pane_alive")
            await server.lane_rulings.tick()
            await _set_seat(store, "astra", status="closed")
            await server.lane_rulings.tick()
            await server.lane_rulings.tick()
            notices = await _loss_notices(store)
            assert len(notices) == 2
            assert json.loads(notices[1]["body"].split("] ", 1)[1])["evidence"] == "seat_closed"
            assert notices[1]["notice_id"] != notices[0]["notice_id"]
        finally:
            store.stop()
    asyncio.run(go())


def test_rebind_to_another_unavailable_authority_is_told_separately():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, _advisor, server, _spawned = await _rulings_rig(store, advisor_pane="pane_dead")
            await store.open_session("fixture-advisor", "second", provider="codex", pane_status="pane_dead")
            await server.lane_rulings.tick()
            assert len(await _loss_notices(store)) == 1
            await store.put("assistant.authority.stream_id", "fixture-advisor:second")
            await server.lane_rulings.tick()
            await server.lane_rulings.tick()
            notices = await _loss_notices(store)
            assert len(notices) == 2
            assert json.loads(notices[1]["body"].split("] ", 1)[1])["authority"] == "fixture-advisor:second"
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("setup", ["unknown_pane", "disabled", "unconfigured", "ready"])
def test_no_authority_loss_notice_without_proof_of_loss(setup):
    """An unknown pane state (as right after a daemon start) is not a death."""
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            _root, _advisor, server, _spawned = await _rulings_rig(
                store, authority=None if setup == "unconfigured" else ADVISOR)
            if setup == "unknown_pane":
                await _set_seat(store, "astra", pane_status="pane_unknown")
            if setup == "disabled":
                await store.put("assistant.authority.stream_id", "disabled")
            for _ in range(3):
                await server.lane_rulings.tick()
            notices = await _loss_notices(store)
            if setup == "unconfigured":
                assert len(notices) == 1
                assert json.loads(notices[0]["body"].split("] ", 1)[1])["event"] == "authority_unconfigured"
            else:
                assert notices == []
        finally:
            store.stop()
    asyncio.run(go())


def test_authority_seat_that_does_not_exist_is_told_once():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            _root, _advisor, server, _spawned = await _rulings_rig(store, authority="fixture-advisor:missing")
            await server.lane_rulings.tick()
            await server.lane_rulings.tick()
            notices = await _loss_notices(store)
            assert len(notices) == 1
            assert json.loads(notices[0]["body"].split("] ", 1)[1])["evidence"] == "seat_unknown"
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize("action,state,outcome", [
    ("spawn", "done", {"type": "spawn.ok", "ok": True, "state": "ready", "stream_id": "fixture:new",
                       "admitted_count": 1, "admitted_sessions": ["fixture:new"],
                       "admitted_scope": "idempotency_key", "admitted_set_authoritative": True,
                       "initial_prompt_delivery": {"state": "delivered", "stage_path": "/synthetic/staging"}}),
    ("spawn", "release_blocked", {"type": "spawn.error", "ok": False, "error_code": "fixture_failure", "reason": "Entire failure reason"}),
    ("session_close", "approved_but_not_closed", {"type": "close.error", "ok": False, "error": "target_generation_changed"}),
    ("session_close", "done", {"type": "close.already_closed", "ok": True, "already_closed": True}),
    ("spawn", "denied", None),
    ("spawn", "revised", None),
])
def test_notice_trim_ruling_result_keeps_truth_without_session(action, state, outcome):
    from types import SimpleNamespace
    from assistant_lane_rulings import AssistantLaneRulings
    async def run():
        class Capture:
            async def submit(self, fn): return None  # no earlier notice in this fixture
            async def enqueue_outbound_notice(self, **kw): self.notice = kw
        capture = Capture()
        payload = None if outcome is None else {**outcome, "session": {
            "usage": {"input_total": 999}, "observer_binding": {"path": "/synthetic/observer"},
            "prompt_staging": "x" * 4000}}
        request = {"ruling_request_id": "fixture-ruling", "action": action, "state": state,
                   "target_stream_id": "fixture:new", "requester_stream_id": "fixture:lead",
                   "requester_generation": "fixture-generation", "authority_stream_id": "fixture:authority",
                   "ruling": "approve" if state not in {"denied", "revised"} else state,
                   "reason": "Entire ruling reason", "conditions": "Preserve every condition",
                   "outcome_json": json.dumps(payload) if payload is not None else None}
        await AssistantLaneRulings(SimpleNamespace(store=capture))._result_notice(request)
        body = capture.notice["body"]
        assert len(body.encode()) <= 1024
        notice = json.loads(body.split("] ", 1)[1])
        for key in ("ruling", "state", "action", "reason", "conditions"):
            assert notice[key] == request[key]
        assert notice["detail_ref"] == {"table": "v2_assistant_lane_rulings", "ruling_request_id": "fixture-ruling"}
        assert "session" not in (notice["outcome"] or {})
        if outcome is not None:
            for key in ("type", "ok", "state", "stream_id", "error", "error_code", "reason", "already_closed"):
                if key in outcome: assert notice["outcome"][key] == outcome[key]
            if action == "spawn" and state == "done":
                assert notice["outcome"]["initial_prompt_delivery"] == {"state": "delivered"}
                assert notice["outcome"]["admitted_sessions"] == ["fixture:new"]
    asyncio.run(run())


def test_notice_trim_ruling_detail_is_exact_and_conditions_are_not_truncated():
    from types import SimpleNamespace
    from assistant_lane_rulings import AssistantLaneRulings
    async def run():
        store = Store(":memory:"); store.start()
        try:
            rulings = AssistantLaneRulings(SimpleNamespace(store=store))
            conditions = "retain this condition; " * 120
            outcome = json.dumps({"type": "spawn.ok", "stream_id": "fixture:new",
                                  "session": {"usage": {"input_total": 456}, "observer_binding": {"fixture": True}}})
            def seed(c):
                with c:
                    for rid, created in (("fixture-first", 1), ("fixture-later", 2)):
                        c.execute("INSERT INTO v2_assistant_lane_rulings (ruling_request_id,request_key,action,intent_digest,intent_json,requester_stream_id,requester_generation,authority_stream_id,authority_generation,created_at,deadline,state,target_stream_id,ruling,reason,conditions,outcome_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                  (rid, rid, "spawn", "fixture-hash", "{}", "fixture:lead", "g", "fixture:authority", "g", created, 3, "done", "fixture:new", "approve", "reason", conditions, outcome))
            await store.submit(seed)
            original = await rulings._fetch("fixture-first")
            await rulings._result_notice(original)
            body = await store.submit(lambda c: c.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id='assistant-lane-ruling-result:fixture-first'").fetchone()[0])
            notice = json.loads(body.split("] ", 1)[1])
            assert notice["conditions"] == conditions
            exact = await rulings._fetch(notice["detail_ref"]["ruling_request_id"])
            assert exact["outcome_json"] == outcome and exact["conditions"] == conditions
            assert (await rulings.latest_for_target("fixture:new"))["ruling_request_id"] == "fixture-later"
            assert "session" not in notice["outcome"]
        finally: store.stop()
    asyncio.run(run())


class LinkCheckingSpawn(RecordingSpawn):
    """The production item (1) gate's shape: refuse an unassigned commission."""
    def __init__(self):
        super().__init__()
        self.resolved = []

    async def _resolve_spec_binding(self, msg, host, name):
        return {"assigned_spec_id": msg.get("spec_id")}

    async def _work_link_refusal(self, msg, binding):
        from sessions import VerbError
        self.resolved.append(binding.get("assigned_spec_id"))
        return None if binding.get("assigned_spec_id") else VerbError(
            "work_assignment_required", "commission needs an assigned spec")


def test_ruled_lead_spawn_checks_assignment_at_admission_not_release():
    from sessions import VerbError

    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, _advisor, server, spawned = await _rulings_rig(store, spawnctl=LinkCheckingSpawn())
            with pytest.raises(VerbError) as exc:
                await server._on_spawn({**_spawn_msg(root, "unassigned"), "spec_id": None})
            assert exc.value.code == "spawn_preflight_failed"
            assert exc.value.extra["errors"][0]["code"] == "work_assignment_required"
            reply = await server._on_spawn({**_spawn_msg(root, "linked"), "spec_id": "spec_demo__linked"})
            assert reply["type"] == "spawn.pending_ruling"
            # A retry of the admitted request is never re-gated.
            again = await server._on_spawn({**_spawn_msg(root, "linked"), "spec_id": "spec_demo__linked"})
            assert again["ruling_request_id"] == reply["ruling_request_id"]
            assert spawned.resolved == [None, "spec_demo__linked"]
        finally:
            store.stop()

    asyncio.run(go())


def test_covered_fd_spawn_of_any_non_qa_role_waits_for_approval():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, advisor, server, spawned = await _rulings_rig(store, spawnctl=LinkCheckingSpawn())
            for index, role in enumerate(("planner", None)):
                msg = {**_spawn_msg(root, f"covered-{index}"), "spec_id": "spec_demo__linked"}
                if role is None:
                    msg.pop("role")
                else:
                    msg["role"] = role
                reply = await server._on_spawn(msg)
                assert reply["type"] == "spawn.pending_ruling"
                row = await server.lane_rulings._fetch(reply["ruling_request_id"])
                assert row["covered"] == 1 and row["state"] == "pending"
                assert len(spawned.calls) == index
                await server._on_assistant_ruling({
                    "ruling_request_id": reply["ruling_request_id"], "request_id": f"approve-{index}",
                    "ruling": "approve", "_auth_context": {"token_verified": True,
                    "stream_id": ADVISOR, "session_generation": advisor["session_generation"]},
                })
                assert len(spawned.calls) == index + 1
        finally:
            store.stop()
    asyncio.run(go())


def test_covered_fd_spawn_without_spec_is_refused_work_assignment_required():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, _advisor, server, spawned = await _rulings_rig(store, spawnctl=LinkCheckingSpawn())
            msg = _spawn_msg(root, "no-spec")
            msg.pop("spec_id")
            with pytest.raises(VerbError) as exc:
                await server._on_spawn(msg)
            assert exc.value.code == "spawn_preflight_failed"
            assert exc.value.extra["errors"][0]["code"] == "work_assignment_required"
            assert spawned.calls == []
            count = await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_assistant_lane_rulings").fetchone()[0])
            assert count == 0
        finally:
            store.stop()
    asyncio.run(go())


def test_fd_qa_commission_lead_owned_worker_and_handoff_are_not_held():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, _advisor, server, spawned = await _rulings_rig(store)
            lead = await store.open_session("fixture-lead", "owned", provider="codex", parent_stream_id=ROOT)
            messages = [
                {**_spawn_msg(root, "qa-control"), "role": "qa"},
                {**_spawn_msg(root, "lead-control"), "role": "worker", "_auth_context": {
                    "token_verified": True, "stream_id": "fixture-lead:owned",
                    "session_generation": lead["session_generation"]}},
                {**_spawn_msg(root, "handoff-control"), "handoff": True},
            ]
            for msg in messages:
                assert (await server._on_spawn(msg))["type"] == "spawn.ok"
            assert len(spawned.calls) == len(messages)
            count = await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_assistant_lane_rulings").fetchone()[0])
            assert count == 0
        finally:
            store.stop()
    asyncio.run(go())


def test_covered_request_stays_pending_past_deadline_and_accepts_late_approval():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, advisor, server, spawned = await _rulings_rig(store, spawnctl=LinkCheckingSpawn())
            server.lane_rulings.sla_s = 1
            reply = await server._on_spawn({**_spawn_msg(root, "overdue-covered"),
                                            "spec_id": "spec_demo__linked"})
            rid = reply["ruling_request_id"]
            await store.submit(lambda c: c.execute(
                "UPDATE v2_assistant_lane_rulings SET deadline=0 WHERE ruling_request_id=?", (rid,)))
            await server.lane_rulings.tick()
            await server.lane_rulings.tick()
            assert (await server.lane_rulings._fetch(rid))["state"] == "pending"
            assert spawned.calls == []
            ids = await store.submit(lambda c: [r[0] for r in c.execute(
                "SELECT notice_id FROM v2_outbound_notices WHERE notice_id IN (?,?)",
                (f"assistant-lane-ruling:{rid}:overdue:{advisor['session_generation']}",
                 f"assistant-lane-ruling-overdue:{rid}"))])
            assert len(ids) == 2 and len(set(ids)) == 2
            result = await server._on_assistant_ruling({
                "ruling_request_id": rid, "request_id": "approve-late", "ruling": "approve",
                "_auth_context": {"token_verified": True, "stream_id": ADVISOR,
                                  "session_generation": advisor["session_generation"]}})
            assert result["state"] == "done" and len(spawned.calls) == 1
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.parametrize(("settlement", "provider"), [
    ("before_enqueue", "codex"), ("after_enqueue", "codex"),
    ("after_enqueue", "shell"), ("pending", "codex"),
])
def test_overdue_notice_delivery_requires_pending_ruling(tmp_path, monkeypatch, settlement, provider):
    from front_desk_ingress_replay import DESK, HOST, harness

    async def go():
        async with harness(tmp_path) as h:
            dispatch, store, queue = h["dispatch"], h["store"], h["queue"]
            rulings = h["server"].lane_rulings
            held = await dispatch({
                "type": "spawn", "host": HOST, "session_name": "overdue-lane",
                "role": "lead", "request_id": "overdue", "idempotency_key": "overdue",
                "spec_id": "spec_fixture__ingress", "objective": "Synthetic approved lane",
            }, "desk")
            assert held["type"] == "spawn.pending_ruling"
            rid = held["ruling_request_id"]
            await rulings.stop()
            await store.submit(lambda conn: conn.execute(
                "UPDATE v2_assistant_lane_rulings SET deadline=0 WHERE ruling_request_id=?", (rid,)))

            async def deny():
                result = await dispatch({
                    "type": "assistant.ruling", "request_id": "deny", "ruling_request_id": rid,
                    "ruling": "deny", "reason": "Synthetic denial",
                }, "advisor")
                assert result["state"] == "denied"

            if settlement == "before_enqueue":
                enqueue_request = rulings._enqueue_notice

                async def enqueue_then_deny(row):
                    await enqueue_request(row)
                    await deny()

                monkeypatch.setattr(rulings, "_enqueue_notice", enqueue_then_deny)
            await rulings.tick(periodic=True)
            if settlement == "after_enqueue":
                await deny()

            overdue_id = f"assistant-lane-ruling-overdue:{rid}"
            overdue_rows = await store.submit(lambda conn: conn.execute(
                "SELECT count(*) FROM v2_outbound_notices WHERE notice_id=? OR notice_id LIKE ?",
                (overdue_id, f"assistant-lane-ruling:{rid}:overdue:%")).fetchone()[0])
            assert overdue_rows == (0 if settlement == "before_enqueue" else 2)
            if provider == "shell":
                await store.update_session(HOST, "v2-test", provider=provider)
                await h["sessions"].refresh()
                assert h["sessions"].get(DESK)["provider"] == "shell"
            assert await queue.deliver_now(overdue_id) is (settlement == "pending")
            if settlement == "after_enqueue":
                overdue = await store.submit(lambda conn: conn.execute(
                    "SELECT terminal_at, delivered_at FROM v2_outbound_notices WHERE notice_id=?",
                    (overdue_id,)).fetchone())
                assert overdue["terminal_at"] and overdue["delivered_at"] is None
            if settlement == "pending":
                assert "request still pending" in h["provider"].pastes[0]
            else:
                assert await store.get_tell_delivery(overdue_id) is None
                if provider == "shell":
                    await store.update_session(HOST, "v2-test", provider="codex")
                    await h["sessions"].refresh()
                assert await queue.deliver_now(f"assistant-lane-ruling-result:{rid}")
                assert '"state":"denied"' in h["provider"].pastes[0]
            assert len(h["provider"].pastes) == 1
            assert sum(event["kind"] == "USER" for event in await store.fetch_session_event_tail(DESK, limit=10)) == 1
    asyncio.run(go())


@pytest.mark.parametrize("role", ["requester", "authority"])
def test_overdue_notice_eligibility_requires_current_custody_and_seat_generation(role):
    from assistant_lane_rulings import overdue_recipient_is_current_conn

    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, _, server, _ = await _rulings_rig(store)
            rulings = server.lane_rulings
            held = await server._on_spawn(_spawn_msg(root, "overdue-custody"))
            rid = held["ruling_request_id"]
            await rulings.stop()
            original = await rulings._fetch(rid)
            source, source_generation = original[f"{role}_stream_id"], original[f"{role}_generation"]
            target = "fixture-target:successor"
            seat = await store.open_session("fixture-target", "successor", provider="codex")
            target_generation = seat["session_generation"]
            await store.submit(lambda conn: conn.execute(
                "UPDATE v2_assistant_lane_rulings SET deadline=0 WHERE ruling_request_id=?", (rid,)))

            async def eligible(stream_id, generation):
                return await store.submit(lambda conn: overdue_recipient_is_current_conn(
                    conn, rid, role, stream_id, generation,
                ))

            assert await eligible(source, source_generation)

            def record_fixture_transfer(conn):
                with conn:
                    conn.execute("INSERT INTO v2_host_transfers VALUES (?,?,?,?,?,?,?,?)",
                                 ("fixture-transfer", "fixture-chat:assistant", "fixture-input",
                                  "fixture-dispatch", "fixture-digest", "committed", 0, "{}"))
                    conn.execute("INSERT INTO v2_host_transfer_seats "
                                 "(command_id,source,source_generation,target,target_generation,ready) "
                                 "VALUES (?,?,?,?,?,1)",
                                 ("fixture-transfer", source, source_generation, target, target_generation))

            await store.submit(record_fixture_transfer)
            assert not await eligible(source, source_generation)
            assert await eligible(target, target_generation)
            await store.submit(lambda conn: conn.execute(
                "UPDATE v2_session_generations SET generation='reopened' WHERE host=? AND session_name=?",
                ("fixture-target", "successor")))
            assert not await eligible(target, target_generation)
        finally:
            store.stop()
    asyncio.run(go())


def test_covered_column_is_added_to_an_existing_database_once(tmp_path):
    import sqlite3
    from assistant_lane_rulings import RULING_REQUESTS_DDL
    original_ddl = """CREATE TABLE IF NOT EXISTS v2_assistant_lane_rulings (
        ruling_request_id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
        action TEXT NOT NULL, intent_digest TEXT NOT NULL, intent_json TEXT NOT NULL,
        requester_stream_id TEXT NOT NULL, requester_generation TEXT NOT NULL,
        authority_stream_id TEXT NOT NULL, authority_generation TEXT NOT NULL,
        target_stream_id TEXT, target_generation TEXT, linked_from TEXT,
        created_at REAL NOT NULL, deadline REAL NOT NULL, state TEXT NOT NULL,
        ruling TEXT, reason TEXT, conditions TEXT, ruling_key TEXT, ruling_digest TEXT,
        outcome_json TEXT, mirror_sent INTEGER NOT NULL DEFAULT 0)"""
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute(original_ddl)
        conn.execute("INSERT INTO v2_assistant_lane_rulings "
                     "(ruling_request_id,request_key,action,intent_digest,intent_json,"
                     "requester_stream_id,requester_generation,authority_stream_id,"
                     "authority_generation,created_at,deadline,state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("legacy", "legacy", "spawn", "digest", "{}", "a:b", "g", "c:d", "h", 1, 2, "done"))
    async def open_and_check(db):
        store = Store(str(db)); store.start()
        try:
            return await store.submit(lambda c: (
                [tuple(r) for r in c.execute("PRAGMA table_info(v2_assistant_lane_rulings)")],
                c.execute("SELECT covered FROM v2_assistant_lane_rulings WHERE ruling_request_id='legacy'").fetchone()[0]
                if str(db) != ":memory:" else None))
        finally:
            store.stop()
    first, old_value = asyncio.run(open_and_check(path))
    second, second_value = asyncio.run(open_and_check(path))
    fresh, _ = asyncio.run(open_and_check(":memory:"))
    assert first == second and old_value == second_value == 0
    assert [r[1] for r in first].count("covered") == 1
    assert [r[1] for r in fresh].count("covered") == 1
    assert "covered" in RULING_REQUESTS_DDL


def test_fd_resume_is_not_held():
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, _advisor, server, spawned = await _rulings_rig(store)
            reply = await server._on_spawn({**_spawn_msg(root, "resume-control"),
                                            "resume_session_id": "12345678-1234-4234-8234-123456789abc"})
            assert reply["type"] == "spawn.ok" and len(spawned.calls) == 1
            count = await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_assistant_lane_rulings").fetchone()[0])
            assert count == 0
        finally:
            store.stop()
    asyncio.run(go())


async def _covered_send_rig(tmp_path):
    from comms import Comms
    from test_send_semantics import FakeTmux, FakeHosts, FakeBlobStore
    store = Store(":memory:"); store.start()
    root, advisor, server, _ = await _rulings_rig(store)
    tmux = FakeTmux()
    sessions = assemble_sessions(store, tmux=tmux, local_host="localhost")
    target = await sessions.open("localhost", "covered-target", provider="claude",
                                 assigned_spec_id="spec_demo__linked")
    server.sessions = sessions
    server.comms = Comms(store, sessions, SpawnCtl(store, sessions, tmux=tmux),
                         hosts=FakeHosts(tmux), blob_store=FakeBlobStore(),
                         attachment_root=tmp_path / "attachments")
    return store, root, advisor, target, server, tmux


def _covered_send_msg(root, msg_id):
    return {"type": "send", "to_stream_id": "localhost:covered-target", "msg_id": msg_id,
            "request_id": f"rpc-{msg_id}", "text": "Implement the approved task",
            "from_stream_id": ROOT, "_auth_context": {"token_verified": True, "stream_id": ROOT,
                                                      "session_generation": root["session_generation"]}}


def test_covered_fd_send_waits_and_deny_delivers_nothing(tmp_path):
    async def go():
        store, root, advisor, _target, server, tmux = await _covered_send_rig(tmp_path)
        try:
            msg = _covered_send_msg(root, 1)
            held = await server._on_send(msg)
            rid = held["ruling_request_id"]
            assert held["type"] == "send.result" and held["delivery"] == "not_landed"
            assert held["queued_for_redelivery"] is True and held["reason"] == "pending_ruling"
            assert tmux.pastes == []
            assert await store.get_send_receipt("localhost:covered-target", f"ruled-send:{rid}") is None
            auth = {"token_verified": True, "stream_id": ADVISOR,
                    "session_generation": advisor["session_generation"]}
            await server._on_assistant_ruling({"request_id": "approve-send", "ruling_request_id": rid,
                                               "ruling": "approve", "_auth_context": auth})
            receipt = await store.get_send_receipt("localhost:covered-target", f"ruled-send:{rid}")
            assert len(tmux.pastes) == 1 and receipt["delivery"] == "landed"
            denied_msg = _covered_send_msg(root, 2)
            denied = await server._on_send(denied_msg)
            denied_rid = denied["ruling_request_id"]
            await server._on_assistant_ruling({"request_id": "deny-send", "ruling_request_id": denied_rid,
                                               "ruling": "deny", "reason": "scope", "_auth_context": auth})
            refused = await server._on_send(denied_msg)
            assert refused["type"] == "send.ruling_refused" and refused["reason"] == "scope"
            assert len(tmux.pastes) == 1
            assert await store.get_send_receipt("localhost:covered-target", f"ruled-send:{denied_rid}") is None
            await store.update_session("localhost", "covered-target", assigned_spec_id="")
            with pytest.raises(VerbError) as exc:
                await server._on_send(_covered_send_msg(root, 3))
            assert exc.value.code == "work_assignment_required"
        finally:
            store.stop()
    asyncio.run(go())


def test_covered_send_deny_is_accepted_when_target_generation_is_stale(tmp_path):
    async def go():
        store, root, advisor, target, server, tmux = await _covered_send_rig(tmp_path)
        try:
            one = await server._on_send(_covered_send_msg(root, 10))
            rid = one["ruling_request_id"]
            close = await server.lane_rulings._create(action="session_close", key="stale-close-control",
                intent={"type": "close"}, requester=ROOT, requester_generation=root["session_generation"],
                binding=await server.lane_rulings.binding(), target="localhost:covered-target",
                target_generation=target["session_generation"])
            await store.submit(lambda c: (c.execute(
                "UPDATE v2_session_generations SET generation='replacement' WHERE host='localhost' AND session_name='covered-target'"), c.commit()))
            auth = {"token_verified": True, "stream_id": ADVISOR,
                    "session_generation": advisor["session_generation"]}
            with pytest.raises(VerbError, match="assistant_ruling_target_generation_changed"):
                await server._on_assistant_ruling({"ruling_request_id": rid, "request_id": "stale-approve",
                                                   "ruling": "approve", "_auth_context": auth})
            changed = await store.fetch_session("localhost", "covered-target")
            assert changed["session_generation"] != (await server.lane_rulings._fetch(rid))["target_generation"]
            result = await server._on_assistant_ruling({"ruling_request_id": rid, "request_id": "stale-deny",
                                                        "ruling": "deny", "reason": "replaced", "_auth_context": auth})
            assert result["state"] == "denied" and tmux.pastes == []
            count = await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_assistant_lane_rulings WHERE covered=1 AND state IN ('pending','approved')").fetchone()[0])
            assert count == 0
            with pytest.raises(ValueError, match="assistant_ruling_target_generation_changed"):
                await server.lane_rulings.ruling({"ruling_request_id": close["ruling_request_id"],
                    "request_id": "stale-close-deny", "ruling": "deny", "reason": "replaced"},
                    actor_stream_id=ADVISOR, actor_generation=advisor["session_generation"])
        finally:
            store.stop()
    asyncio.run(go())


def test_same_key_identical_digest_reuses_row_and_changed_digest_is_refused(tmp_path):
    async def go():
        store, root, advisor, _target, server, tmux = await _covered_send_rig(tmp_path)
        try:
            auth = {"token_verified": True, "stream_id": ADVISOR,
                    "session_generation": advisor["session_generation"]}
            msg = _covered_send_msg(root, 20)
            first, retry = await asyncio.gather(server._on_send(msg),
                                                 server._on_send({**msg, "request_id": "retry-20"}))
            rid = first["ruling_request_id"]
            assert retry["ruling_request_id"] == rid
            with pytest.raises(VerbError, match="assistant_ruling_intent_changed"):
                await server._on_send({**msg, "text": "A different task", "request_id": "changed-20"})
            await server._on_assistant_ruling({"request_id": "approve-20", "ruling_request_id": rid,
                                               "ruling": "approve", "_auth_context": auth})
            final = await server._on_send({**msg, "request_id": "after-done"})
            assert final["ruling_request_id"] == rid and len(tmux.pastes) == 1
            count = await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_assistant_lane_rulings WHERE action='send'").fetchone()[0])
            assert count == 1
            spawned = LinkCheckingSpawn()
            server.spawnctl = spawned
            spawn = {**_spawn_msg(root, "identity-spawn"), "spec_id": "spec_demo__linked"}
            a, b = await asyncio.gather(server._on_spawn(spawn),
                                        server._on_spawn({**spawn, "request_id": "spawn-retry"}))
            spawn_rid = a["ruling_request_id"]
            assert b["ruling_request_id"] == spawn_rid and spawned.calls == []
            with pytest.raises(VerbError, match="assistant_ruling_intent_changed"):
                await server._on_spawn({**spawn, "objective": "Different task", "request_id": "changed"})
            await server._on_assistant_ruling({"request_id": "approve-spawn-identity",
                "ruling_request_id": spawn_rid, "ruling": "approve", "_auth_context": auth})
            after = await server._on_spawn({**spawn, "request_id": "spawn-after-done"})
            assert after["ruling_request_id"] == spawn_rid and len(spawned.calls) == 1
            await server.lane_rulings.configure("disabled", actor_stream_id=ROOT,
                                                 actor_generation=root["session_generation"])
            after_disable = await server._on_spawn({**spawn, "request_id": "spawn-after-disable"})
            assert after_disable["ruling_request_id"] == spawn_rid and len(spawned.calls) == 1
            count = await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_assistant_lane_rulings WHERE action='spawn'").fetchone()[0])
            assert count == 1
        finally:
            store.stop()
    asyncio.run(go())


@pytest.mark.asyncio
async def test_upgrade_retires_orphans_without_launching_or_answering():
    store = Store(":memory:")
    store.start()
    try:
        root, _, server, spawned = await _rulings_rig(store, authority="")
        rules = server.lane_rulings
        await store.put("assistant.authority.stream_id", "")
        start = _spawn_msg(root, "old")
        held = await server._on_spawn(start)
        advice = dict(work_item="none", body="Check this", request_id="old")
        actor = dict(actor_stream_id=ROOT, actor_generation=root["session_generation"])
        asked = await rules.advise(advice, **actor)
        # Recreate the previous service's two pending requests on a fresh installation.
        def unconfigured(conn):
            with conn:
                conn.execute("DELETE FROM kv WHERE k='assistant.authority.stream_id'")
        await store.submit(unconfigured)
        await rules.tick()
        for request in (held, asked):
            row = await rules._fetch(request["ruling_request_id"])
            assert row["state"] == "release_blocked" and not row["ruling"] and not row["answer"]
        assert (await server._on_spawn(start))["type"] == "spawn.ruling_refused"
        assert not spawned.calls
        with pytest.raises(VerbError, match="No advisor"):
            await rules.advise(advice, **actor)
        assert (await server._on_spawn(_spawn_msg(root, "new")))["type"] == "spawn.ok"
        assert len(spawned.calls) == 1
    finally:
        store.stop()


def test_covered_request_holds_when_authority_unavailable_or_unconfigured():
    async def go():
        for state in ("unavailable", "unconfigured", "same_primary"):
            store = Store(":memory:"); store.start()
            try:
                root, _advisor, server, spawned = await _rulings_rig(
                    store, advisor_pane="pane_dead" if state == "unavailable" else "pane_alive",
                    authority=None if state == "unconfigured" else (ROOT if state == "same_primary" else ADVISOR),
                    spawnctl=LinkCheckingSpawn())
                if state == "unconfigured":  # An advisor was chosen once and taken back.
                    await store.put("assistant.authority.stream_id", "")
                reply = await server._on_spawn({**_spawn_msg(root, f"held-{state}"),
                                                "spec_id": "spec_demo__linked"})
                row = await server.lane_rulings._fetch(reply["ruling_request_id"])
                assert row["covered"] == 1 and row["state"] == "pending" and spawned.calls == []
                if state != "unavailable":
                    assert not row["authority_stream_id"] and not row["authority_generation"]
                    request_notices = await store.submit(lambda c: c.execute(
                        "SELECT count(*) FROM v2_outbound_notices WHERE kind='assistant_lane_ruling_request'").fetchone()[0])
                    assert request_notices == 0
                await server.lane_rulings.tick()
                await server.lane_rulings.tick()
                assert (await server.lane_rulings._fetch(reply["ruling_request_id"]))["state"] == "pending"
                assert len(await _loss_notices(store)) == 1
            finally:
                store.stop()
    asyncio.run(go())

    async def configure_pending(value):
        store = Store(":memory:"); store.start()
        try:
            root, _advisor, server, spawned = await _rulings_rig(store, spawnctl=LinkCheckingSpawn())
            await store.update_session("fixture-root", "primary", pane_status="pane_alive")
            covered = await server._on_spawn({**_spawn_msg(root, "configure-held"), "spec_id": "spec_demo__linked"})
            lane = await store.open_session("fixture-chat", "close-control", provider="codex", role="lead",
                                            parent_stream_id=ROOT, pane_status="pane_alive")
            await server.lane_rulings._record_ownership({"requester_stream_id": ROOT,
                "requester_generation": root["session_generation"], "ruling_request_id": "earlier"},
                "fixture-chat:close-control", lane["session_generation"])
            async def report(*args, **kwargs):
                return {"report_id": "report", "summary": "done", "qa_verdict": "accept"}
            store.find_report = report
            closed = []
            async def close(*args, **kwargs):
                closed.append(True)
                return {"already_closed": False, "session": lane, "reap_status": "done"}
            server.sessions.close = close
            close_reply = await server._on_close({"type": "close", "host": "fixture-chat", "session_name": "close-control",
                "request_id": "close-on-rebind", "_auth_context": {"token_verified": True, "stream_id": ROOT,
                "session_generation": root["session_generation"]}})
            await server.lane_rulings.configure(value, actor_stream_id=ROOT, actor_generation=root["session_generation"], brief_file=__file__)
            assert (await server.lane_rulings._fetch(covered["ruling_request_id"]))["state"] == "pending"
            assert (await server.lane_rulings._fetch(close_reply["ruling_request_id"]))["state"] == "done"
            assert spawned.calls == [] and closed == [True]
        finally:
            store.stop()
    asyncio.run(configure_pending(""))
    asyncio.run(configure_pending(ROOT))


def test_pending_covered_request_follows_rebind_and_old_authority_cannot_rule():
    from assistant_lane_rulings import AssistantLaneRulings
    async def go():
        store = Store(":memory:"); store.start()
        try:
            root, advisor, server, spawned = await _rulings_rig(store, spawnctl=LinkCheckingSpawn())
            new = await store.open_session("fixture-advisor", "new", provider="codex", pane_status="pane_alive")
            held = await server._on_spawn({**_spawn_msg(root, "rebind"), "spec_id": "spec_demo__linked"})
            rid = held["ruling_request_id"]
            original_id = f"assistant-lane-ruling:{rid}:{advisor['session_generation']}"
            body = await store.submit(lambda c: c.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id=?", (original_id,)).fetchone()[0])
            await store.submit(lambda c: (c.execute(
                "UPDATE v2_outbound_notices SET delivered_at='2026-11-01T00:00:00Z' WHERE notice_id=?", (original_id,)), c.commit()))
            await server.lane_rulings.configure("fixture-advisor:new", actor_stream_id=ROOT,
                                                 actor_generation=root["session_generation"], brief_file=__file__)
            row = await server.lane_rulings._fetch(rid)
            assert (row["authority_stream_id"], row["authority_generation"]) == (
                "fixture-advisor:new", new["session_generation"])
            new_id = f"assistant-lane-ruling:{rid}:{new['session_generation']}"
            rebound = await store.submit(lambda c: c.execute(
                "SELECT body,dedupe_key,tell_id FROM v2_outbound_notices WHERE notice_id=?", (new_id,)).fetchone())
            assert tuple(rebound) == (body, new_id, new_id)
            assert await store.submit(lambda c: c.execute(
                "SELECT delivered_at FROM v2_outbound_notices WHERE notice_id=?", (original_id,)).fetchone()[0])
            with pytest.raises(VerbError, match="assistant_ruling_authority_unverified"):
                await server._on_assistant_ruling({"ruling_request_id": rid, "request_id": "old-authority",
                    "ruling": "approve", "_auth_context": {"token_verified": True, "stream_id": ADVISOR,
                    "session_generation": advisor["session_generation"]}})
            await server.lane_rulings.tick()
            await AssistantLaneRulings(server).tick()
            count = await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_outbound_notices WHERE notice_id=?", (new_id,)).fetchone()[0])
            assert count == 1
            await store.submit(lambda c: (c.execute(
                "UPDATE v2_session_generations SET generation='new-generation' WHERE host='fixture-advisor' AND session_name='new'"), c.commit()))
            await server.lane_rulings.configure("fixture-advisor:new", actor_stream_id=ROOT,
                                                 actor_generation=root["session_generation"], brief_file=__file__)
            row = await server.lane_rulings._fetch(rid)
            assert row["authority_generation"] == "new-generation"
            fresh_id = f"assistant-lane-ruling:{rid}:new-generation"
            fresh = await store.submit(lambda c: c.execute(
                "SELECT body,dedupe_key,tell_id FROM v2_outbound_notices WHERE notice_id=?", (fresh_id,)).fetchone())
            assert tuple(fresh) == (body, fresh_id, fresh_id)
            with pytest.raises(VerbError, match="assistant_ruling_authority_unverified"):
                await server._on_assistant_ruling({"ruling_request_id": rid, "request_id": "old-generation",
                    "ruling": "approve", "_auth_context": {"token_verified": True, "stream_id": "fixture-advisor:new",
                    "session_generation": new["session_generation"]}})
            result = await server._on_assistant_ruling({"ruling_request_id": rid, "request_id": "new-authority",
                "ruling": "approve", "_auth_context": {"token_verified": True, "stream_id": "fixture-advisor:new",
                "session_generation": "new-generation"}})
            assert result["state"] == "done" and len(spawned.calls) == 1
        finally:
            store.stop()
    asyncio.run(go())


def test_covered_send_payload_is_normalized_before_digest_packet_and_release(tmp_path):
    async def go():
        store, root, advisor, _target, server, tmux = await _covered_send_rig(tmp_path)
        try:
            priority = [{"rank": 1, "label": "first", "owner": "lane:one"}]
            await store.submit(lambda c: (c.execute("INSERT INTO v2_assistant_priorities VALUES(?,?,?)", (server.assistant_composite.config.stream_id, 1, json.dumps(priority))), c.commit()))
            msg = _covered_send_msg(root, 30)
            msg.pop("text")
            msg["message"] = "The canonical body"
            held = await server._on_send(msg)
            rid = held["ruling_request_id"]
            row = await server.lane_rulings._fetch(rid)
            intent = json.loads(row["intent_json"])
            assert intent["body"] == "The canonical body" and "message" not in intent and "text" not in intent
            notice = await store.submit(lambda c: c.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id LIKE ?", (f"assistant-lane-ruling:{rid}:%",)).fetchone()[0])
            assert json.loads(notice.split("\n", 1)[1])["prompt_excerpt"] == "The canonical body"
            assert json.loads(notice.split("\n", 1)[1])["priorities"] == {"revision": 1, "items": priority}
            await store.submit(lambda c: (c.execute("UPDATE v2_assistant_priorities SET revision=2,items_json=?", ("[]",)), c.commit()))
            assert json.loads((await server.lane_rulings._fetch(rid))["intent_json"])["_ruling_packet"] == intent["_ruling_packet"]
            with pytest.raises(VerbError, match="assistant_ruling_intent_changed"):
                await server._on_send({**msg, "message": "changed", "request_id": "changed-body"})
            with pytest.raises(VerbError, match="assistant_ruling_send_body_ambiguous"):
                await server._on_send({**msg, "msg_id": 31, "text": "different"})
            auth = {"token_verified": True, "stream_id": ADVISOR,
                    "session_generation": advisor["session_generation"]}
            await server._on_assistant_ruling({"request_id": "approve-body", "ruling_request_id": rid,
                                               "ruling": "approve", "_auth_context": auth})
            assert len(tmux.pastes) == 1 and tmux.pastes[0].endswith("\nThe canonical body")
            delivered = await store.get_send_receipt("localhost:covered-target", f"ruled-send:{rid}", include_display_text=True)
            assert delivered["display_text"] == "The canonical body"
            from test_send_semantics import SHA
            attachments = [{"key": SHA, "mime": "image/png", "width": 1},
                           {"key": SHA, "mime": "image/png", "width": 2}]
            with_images = {**_covered_send_msg(root, 32), "attachments": attachments}
            image_held = await server._on_send(with_images)
            image_rid = image_held["ruling_request_id"]
            image_row = await server.lane_rulings._fetch(image_rid)
            assert json.loads(image_row["intent_json"])["attachments"] == attachments
            with pytest.raises(VerbError, match="assistant_ruling_intent_changed"):
                await server._on_send({**with_images, "request_id": "reordered", "attachments": attachments[::-1]})
            await server._on_assistant_ruling({"request_id": "approve-images", "ruling_request_id": image_rid,
                                               "ruling": "approve", "_auth_context": auth})
            recorded = await store.submit(lambda c: c.execute(
                "SELECT attachments_json FROM v2_send_receipts WHERE request_id=? ORDER BY rowid LIMIT 1",
                (f"ruled-send:{image_rid}",)).fetchone()[0])
            assert json.loads(recorded) == attachments
            count = await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_assistant_lane_rulings WHERE action='send'").fetchone()[0])
            assert count == 2
        finally:
            store.stop()
    asyncio.run(go())


def test_explicit_disable_releases_covered_pending_and_mirrors_once():
    async def go():
        store = Store(":memory:"); store.start()
        try:
            root, _advisor, server, spawned = await _rulings_rig(store, spawnctl=LinkCheckingSpawn())
            held = await server._on_spawn({**_spawn_msg(root, "disable-covered"), "spec_id": "spec_demo__linked"})
            row = await server.lane_rulings._fetch(held["ruling_request_id"])
            assert row.get("covered", 1) == 1 and row["state"] == "pending" and spawned.calls == []
            await server.lane_rulings.configure("disabled", actor_stream_id=ROOT,
                                                 actor_generation=root["session_generation"])
            await server.lane_rulings.tick()
            await server.lane_rulings.tick()
            assert (await server.lane_rulings._fetch(held["ruling_request_id"]))["state"] == "done"
            assert len(spawned.calls) == 1
            events = await store.fetch_session_event_tail("fixture-chat:assistant", limit=50)
            lines = [str(e.get("text") or "") for e in events if "admitted unruled" in str(e.get("text") or "")]
            assert len(lines) == 1
        finally:
            store.stop()
    asyncio.run(go())


def test_approved_spawn_survives_busy_pool_check_with_same_key(monkeypatch):
    async def go():
        store = Store(":memory:")
        store.start()
        try:
            root, advisor, server, spawned = await _rulings_rig(store, spawnctl=LinkCheckingSpawn())
            held = await server._on_spawn(_spawn_msg(root, "busy-check"))
            rid = held["ruling_request_id"]
            keys = []

            async def busy(msg, host):
                keys.append(msg["idempotency_key"])
                raise VerbError("account_pool_busy", retryable=True, action_committed=False)

            with monkeypatch.context() as patch:
                patch.setattr(spawned, "spawn", busy)
                await server._on_assistant_ruling({"ruling_request_id": rid, "request_id": "busy-approve",
                    "ruling": "approve", "_auth_context": {"token_verified": True, "stream_id": ADVISOR,
                    "session_generation": advisor["session_generation"]}})
                assert (await server.lane_rulings._fetch(rid))["state"] == "approved"
            await server.lane_rulings.tick()
            assert (await server.lane_rulings._fetch(rid))["state"] == "done"
            assert len(spawned.calls) == 1 and keys == [spawned.calls[0][0]["idempotency_key"]]
        finally:
            store.stop()
    asyncio.run(go())


def test_unrelated_approved_work_continues_while_another_is_pending():
    async def go():
        store = Store(":memory:"); store.start()
        try:
            root, advisor, server, spawned = await _rulings_rig(store, spawnctl=LinkCheckingSpawn())
            replies = [await server._on_spawn({**_spawn_msg(root, key), "spec_id": "spec_demo__linked"})
                       for key in ("independent-1", "independent-2")]
            await server._on_assistant_ruling({"ruling_request_id": replies[0]["ruling_request_id"],
                "request_id": "independent-approve", "ruling": "approve",
                "_auth_context": {"token_verified": True, "stream_id": ADVISOR,
                                  "session_generation": advisor["session_generation"]}})
            assert len(spawned.calls) == 1
            assert (await server.lane_rulings._fetch(replies[1]["ruling_request_id"]))["state"] == "pending"
        finally:
            store.stop()
    asyncio.run(go())


def test_approved_send_release_has_one_logical_identity_and_truthful_delivery_state(tmp_path, monkeypatch):
    from assistant_lane_rulings import AssistantLaneRulings
    async def go():
        store, root, advisor, _target, server, tmux = await _covered_send_rig(tmp_path)
        try:
            held = await server._on_send(_covered_send_msg(root, 40))
            rid = held["ruling_request_id"]
            auth = {"token_verified": True, "stream_id": ADVISOR,
                    "session_generation": advisor["session_generation"]}
            class Interrupted(BaseException):
                pass
            real = server.comms._materialize_send_plan
            async def interrupt(_plan):
                raise Interrupted()
            monkeypatch.setattr(server.comms, "_materialize_send_plan", interrupt)
            with pytest.raises(Interrupted):
                await server._on_assistant_ruling({"request_id": "approve-interrupted", "ruling_request_id": rid,
                                                   "ruling": "approve", "_auth_context": auth})
            receipt = await store.get_send_receipt("localhost:covered-target", f"ruled-send:{rid}")
            assert receipt and receipt["delivery"] != "landed" and tmux.pastes == []
            monkeypatch.setattr(server.comms, "_materialize_send_plan", real)
            restarted = AssistantLaneRulings(server)
            await restarted.tick()
            assert (await restarted._fetch(rid))["state"] == "approved" and tmux.pastes == []
            restarted.sla_s = 0  # The original durable receipt now exceeds the test SLA.
            await restarted.tick()
            row = await restarted._fetch(rid)
            assert row["state"] == "release_blocked"
            assert json.loads(row["outcome_json"])["error"] == "delivery_unproven"
            await restarted.tick()
            notices = await store.submit(lambda c: list(c.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id=?", (f"assistant-lane-ruling-unproven:{rid}",))))
            assert len(notices) == 1 and f"agent-orch send-receipt localhost:covered-target ruled-send:{rid}" in notices[0][0]
            assert tmux.pastes == []
            assert await store.get_send_receipt("localhost:covered-target", f"ruled-send:{rid}") == receipt
            assert await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_assistant_lane_rulings WHERE covered=1 AND state IN ('pending','approved')").fetchone()[0]) == 0
            # A normal release records the landed proof under a single identity.
            held2 = await server._on_send(_covered_send_msg(root, 41))
            rid2 = held2["ruling_request_id"]
            await server._on_assistant_ruling({"request_id": "approve-normal", "ruling_request_id": rid2,
                                               "ruling": "approve", "_auth_context": auth})
            row2 = await restarted._fetch(rid2)
            receipt2 = await store.get_send_receipt("localhost:covered-target", f"ruled-send:{rid2}")
            assert row2["state"] == "done" and receipt2["delivery"] == "landed"
            assert json.loads(row2["outcome_json"])["receipt_id"] == receipt2["receipt_id"]
            assert len(tmux.pastes) == 1
            await restarted.tick()
            assert len(tmux.pastes) == 1
            # A crash after a paste but before the ruling outcome commit reuses the landed proof.
            held4 = await server._on_send(_covered_send_msg(root, 43))
            rid4 = held4["ruling_request_id"]
            original_mark = server.lane_rulings._mark
            async def interrupt_mark(rid_arg, state, outcome):
                if rid_arg == rid4 and state == "done":
                    raise Interrupted()
                await original_mark(rid_arg, state, outcome)
            monkeypatch.setattr(server.lane_rulings, "_mark", interrupt_mark)
            with pytest.raises(Interrupted):
                await server._on_assistant_ruling({"request_id": "approve-landed-crash", "ruling_request_id": rid4,
                                                   "ruling": "approve", "_auth_context": auth})
            monkeypatch.setattr(server.lane_rulings, "_mark", original_mark)
            assert len(tmux.pastes) == 2
            await restarted.tick()
            assert (await restarted._fetch(rid4))["state"] == "done" and len(tmux.pastes) == 2
            # A definitive transport refusal remains distinguishable from an unproven send.
            held5 = await server._on_send(_covered_send_msg(root, 44))
            rid5 = held5["ruling_request_id"]
            tmux.fail_phase = "not_started"
            await server._on_assistant_ruling({"request_id": "approve-not-landed", "ruling_request_id": rid5,
                                               "ruling": "approve", "_auth_context": auth})
            tmux.fail_phase = None
            row5 = await restarted._fetch(rid5)
            assert row5["state"] == "release_blocked"
            assert json.loads(row5["outcome_json"])["error"] == "send_not_landed"
            # An accepted ruling can no longer release into a replacement seat.
            held3 = await server._on_send(_covered_send_msg(root, 42))
            rid3 = held3["ruling_request_id"]
            await store.submit(lambda c: c.execute(
                "UPDATE v2_assistant_lane_rulings SET state='approved', ruling='approve' WHERE ruling_request_id=?", (rid3,)))
            await store.submit(lambda c: (c.execute(
                "UPDATE v2_session_generations SET generation='replacement' WHERE host='localhost' AND session_name='covered-target'"), c.commit()))
            changed = await store.fetch_session("localhost", "covered-target")
            assert changed["session_generation"] != (await restarted._fetch(rid3))["target_generation"]
            await restarted.tick()
            row3 = await restarted._fetch(rid3)
            assert row3["state"] == "release_blocked"
            assert json.loads(row3["outcome_json"])["error"] == "target_generation_changed"
            assert len(tmux.pastes) == 3  # The fake records the refused paste attempt.
        finally:
            store.stop()
    asyncio.run(go())


def test_covered_notice_carries_work_item_origin_and_send_context(tmp_path, monkeypatch):
    work = tmp_path / "work" / "in_progress" / "demo__linked"
    work.mkdir(parents=True)
    (work / "spec.md").write_text('''---
id: spec_demo__linked
title: Fixture work
status: in_progress
---
## Tracking
- classification: planned
- QA note: "Unexpected EOF while sending the command"
- Operator request (message 12): "Fix send retries without adding a service"

## Goal
Agent interpretation of the work.
''')
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    async def go():
        store, root, _advisor, target, server, _tmux = await _covered_send_rig(tmp_path)
        try:
            other = tmp_path / "work" / "in_progress" / "demo__other"
            other.mkdir(parents=True)
            (other / "spec.md").write_text("---\nid: spec_demo__other\ntitle: Attached only\nstatus: in_progress\n---\n## Goal\nOther goal\n")
            await store.update_session("localhost", "covered-target", spec_ids=["spec_demo__linked", "spec_demo__other"],
                                       assigned_spec_id="spec_demo__linked")
            held = await server._on_send(_covered_send_msg(root, 50))
            rid = held["ruling_request_id"]
            body = await store.submit(lambda c: c.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id LIKE ?",
                (f"assistant-lane-ruling:{rid}:%",)).fetchone()[0])
            packet = json.loads(body.split("\n", 1)[1])
            assert packet["covered"] is True and packet["requester"] == ROOT
            assert packet["target"] == "localhost:covered-target" and packet["msg_id"] == 50
            assert packet["target_generation"] == target["session_generation"]
            assert packet["prompt_excerpt"] == "Implement the approved task"
            item = packet["work_item"]
            assert item["spec_id"] == "spec_demo__linked" and item["title"] == "Fixture work"
            assert item["status"] == "in_progress" and "lane_ids" in item
            assert item["agent_authored_goal"] == "Agent interpretation of the work."
            assert item["origin"] == "Fix send retries without adding a service"
            assert item["origin_line"] == '- Operator request (message 12): "Fix send retries without adding a service"'
            assert item["origin_missing"] is False
            original_spec = (work / "spec.md").read_text()
            (work / "spec.md").write_text('---\nid: spec_demo__linked\ntitle: Fixture work\nstatus: in_progress\n---\n'
                '## Tracking\n- Operator request (message 13): "' + 'o' * 800 + '"\n\n## Goal\n' + 'g' * 800 + '\n')
            long_msg = {**_covered_send_msg(root, 53), "text": "p" * 2000}
            long_held = await server._on_send(long_msg)
            long_body = await store.submit(lambda c: c.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id LIKE ?",
                (f"assistant-lane-ruling:{long_held['ruling_request_id']}:%",)).fetchone()[0])
            long_packet = json.loads(long_body.split("\n", 1)[1])
            assert len(long_packet["prompt_excerpt"]) == 1600
            assert len(long_packet["work_item"]["origin"]) == 600
            assert len(long_packet["work_item"]["origin_line"]) <= 600
            assert len(long_packet["work_item"]["agent_authored_goal"]) == 600
            (work / "spec.md").write_text(original_spec)
            (work / "spec.md").write_text((work / "spec.md").read_text().replace(
                '- Operator request (message 12): "Fix send retries without adding a service"\n', ''))
            missing = await server._on_send(_covered_send_msg(root, 51))
            missing_rid = missing["ruling_request_id"]
            missing_body = await store.submit(lambda c: c.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id LIKE ?",
                (f"assistant-lane-ruling:{missing_rid}:%",)).fetchone()[0])
            missing_item = json.loads(missing_body.split("\n", 1)[1])["work_item"]
            assert missing_item["origin"] is None and missing_item["origin_missing"] is True
            server.spawnctl = LinkCheckingSpawn()
            spawned = await server._on_spawn({**_spawn_msg(root, "packet-spawn"), "spec_id": "spec_demo__linked"})
            spawn_rid = spawned["ruling_request_id"]
            spawn_body = await store.submit(lambda c: c.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id LIKE ?",
                (f"assistant-lane-ruling:{spawn_rid}:%",)).fetchone()[0])
            spawn_packet = json.loads(spawn_body.split("\n", 1)[1])
            assert spawn_packet["covered"] is True and spawn_packet["requester"] == ROOT
            assert spawn_packet["work_item"]["spec_id"] == "spec_demo__linked"
            assert spawn_packet["work_item"]["origin_missing"] is True
            (work / "spec.md").unlink()
            unreadable = await server._on_send(_covered_send_msg(root, 52))
            unreadable_rid = unreadable["ruling_request_id"]
            unreadable_body = await store.submit(lambda c: c.execute(
                "SELECT body FROM v2_outbound_notices WHERE notice_id LIKE ?",
                (f"assistant-lane-ruling:{unreadable_rid}:%",)).fetchone()[0])
            unreadable_packet = json.loads(unreadable_body.split("\n", 1)[1])
            assert unreadable_packet["work_item_error"]
            assert unreadable_packet["work_item"]["title"] == ""
            assert unreadable_packet["work_item"]["status"] == ""
            assert unreadable_packet["work_item"]["agent_authored_goal"] == ""
            assert unreadable_packet["work_item"]["origin"] is None
        finally:
            store.stop()
    asyncio.run(go())


def test_non_covered_actions_keep_deadline_release():
    async def go():
        store = Store(":memory:"); store.start()
        try:
            root, advisor, server, _ = await _rulings_rig(store)
            lane = await store.open_session("fixture-chat", "closing", provider="codex", role="lead",
                                            parent_stream_id=ROOT, pane_status="pane_alive")
            await server.lane_rulings._record_ownership({"requester_stream_id": ROOT,
                "requester_generation": root["session_generation"], "ruling_request_id": "earlier"},
                "fixture-chat:closing", lane["session_generation"])
            async def report(*args, **kwargs):
                return {"report_id": "report", "summary": "done", "qa_verdict": "accept"}
            store.find_report = report
            calls = []
            async def close(*args, **kwargs):
                calls.append(True)
                return {"already_closed": False, "session": lane, "reap_status": "done"}
            server.sessions.close = close
            held = await server._on_close({"type": "close", "host": "fixture-chat", "session_name": "closing",
                "request_id": "close-overdue", "_auth_context": {"token_verified": True, "stream_id": ROOT,
                "session_generation": root["session_generation"]}})
            rid = held["ruling_request_id"]
            await store.submit(lambda c: c.execute(
                "UPDATE v2_assistant_lane_rulings SET deadline=0 WHERE ruling_request_id=?", (rid,)))
            await server.lane_rulings.tick()
            assert len(calls) == 1 and (await server.lane_rulings._fetch(rid))["state"] == "done"
            with pytest.raises(VerbError, match="assistant_ruling_stale"):
                await server._on_assistant_ruling({"ruling_request_id": rid, "request_id": "late-close",
                    "ruling": "deny", "reason": "late", "_auth_context": {"token_verified": True,
                    "stream_id": ADVISOR, "session_generation": advisor["session_generation"]}})
        finally:
            store.stop()
    asyncio.run(go())


def test_typed_qa_send_tell_and_non_fd_send_are_not_held(tmp_path):
    async def go():
        store, root, _advisor, _target, server, tmux = await _covered_send_rig(tmp_path)
        try:
            spec = "spec_demo__linked"
            store.set_spec_identity_resolver(lambda value: value if value == spec else None)
            await store.update_session("fixture-root", "primary", role="lead", spec_id=spec, spec_ids=[spec], assigned_spec_id=spec)
            await store.update_session("localhost", "covered-target", role="qa", spec_id=spec, spec_ids=[spec], parent_stream_id=ROOT)
            qa = {**_covered_send_msg(root, 60), "qa_spec_id": spec, "qa_surface": "admission", "qa_cycle": 1}
            assert (await server._on_send(qa))["delivery"] == "landed"
            before = len(tmux.pastes)
            assert (await server._on_send({**qa, "msg_id": 61, "request_id": "qa-without-cycle", "qa_cycle": None}))["delivery"] == "landed"
            assert len(tmux.pastes) == before + 1
            await store.update_session("localhost", "covered-target", role="worker")
            lead = await store.open_session("fixture-lead", "owned", provider="codex", parent_stream_id=ROOT)
            msg = {**_covered_send_msg(root, 62), "from_stream_id": "fixture-lead:owned",
                   "_auth_context": {"token_verified": True, "stream_id": "fixture-lead:owned",
                                     "session_generation": lead["session_generation"]}}
            assert (await server._on_send(msg))["delivery"] == "landed"
            tell = {**_covered_send_msg(root, 63), "tell_id": "tell-control"}
            assert (await server._on_tell(tell))["type"] == "tell.ok"
            count = await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_assistant_lane_rulings").fetchone()[0])
            assert count == 0
        finally:
            store.stop()
    asyncio.run(go())


def test_completed_same_key_send_returns_recorded_outcome_after_assignment_removal(tmp_path):
    async def go():
        store, root, advisor, _target, server, tmux = await _covered_send_rig(tmp_path)
        try:
            msg = _covered_send_msg(root, 70)
            held = await server._on_send(msg)
            rid = held["ruling_request_id"]
            await server._on_assistant_ruling({"request_id": "approve-removal", "ruling_request_id": rid,
                "ruling": "approve", "_auth_context": {"token_verified": True, "stream_id": ADVISOR,
                "session_generation": advisor["session_generation"]}})
            assert len(tmux.pastes) == 1
            await store.update_session("localhost", "covered-target", assigned_spec_id="")
            replay = await server._on_send({**msg, "request_id": "retry-without-assignment"})
            assert replay["ruling_request_id"] == rid and replay["delivery"] == "landed"
            assert len(tmux.pastes) == 1
            with pytest.raises(VerbError, match="assistant_ruling_intent_changed"):
                await server._on_send({**msg, "request_id": "changed-after-removal", "text": "changed"})
            with pytest.raises(VerbError) as exc:
                await server._on_send(_covered_send_msg(root, 71))
            assert exc.value.code == "work_assignment_required"
            await server.lane_rulings.configure("disabled", actor_stream_id=ROOT,
                                                 actor_generation=root["session_generation"])
            disabled_replay = await server._on_send({**msg, "request_id": "retry-after-disable"})
            assert disabled_replay["ruling_request_id"] == rid and disabled_replay["delivery"] == "landed"
            assert len(tmux.pastes) == 1
        finally:
            store.stop()
    asyncio.run(go())


def test_noncovered_original_authority_can_still_deny_after_rebind():
    async def go():
        store = Store(':memory:'); store.start()
        try:
            root, advisor, server, _ = await _rulings_rig(store)
            request = await server.lane_rulings._create(
                action='session_close', key='qa-close', intent={'reason':'fixture'},
                requester=ROOT, requester_generation=root['session_generation'],
                binding=await server.lane_rulings.binding(), target=ROOT,
                target_generation=root['session_generation'])
            await store.open_session('fixture-advisor', 'replacement', provider='codex', pane_status='pane_alive')
            await server.lane_rulings.configure('fixture-advisor:replacement',
                actor_stream_id=ROOT, actor_generation=root['session_generation'], brief_file=__file__)
            result = await server.lane_rulings.ruling(
                {'ruling_request_id':request['ruling_request_id'], 'request_id':'qa-deny',
                 'ruling':'deny', 'reason':'do not close'},
                actor_stream_id=ADVISOR, actor_generation=advisor['session_generation'])
            assert result['state'] == 'denied'
        finally:
            store.stop()
    asyncio.run(go())

def test_approved_send_replay_returns_recorded_unproven_outcome(tmp_path, monkeypatch):
    async def go():
        store, root, advisor, _, server, tmux = await _covered_send_rig(tmp_path)
        try:
            msg = _covered_send_msg(root, 900)
            held = await server._on_send(msg)
            rid = held['ruling_request_id']
            class Interrupted(BaseException): pass
            real = server.comms._materialize_send_plan
            async def interrupt(_plan): raise Interrupted()
            monkeypatch.setattr(server.comms, '_materialize_send_plan', interrupt)
            with pytest.raises(Interrupted):
                await server.lane_rulings.ruling(
                    {'ruling_request_id':rid,'request_id':'qa-approve','ruling':'approve'},
                    actor_stream_id=ADVISOR, actor_generation=advisor['session_generation'])
            monkeypatch.setattr(server.comms, '_materialize_send_plan', real)
            restarted = AssistantLaneRulings(server)
            await restarted.tick()
            row = await restarted._fetch(rid)
            recorded = json.loads(row['outcome_json'])
            assert row['state'] == 'approved' and recorded['receipt_id']
            replay = await server._on_send({**msg,'request_id':'qa-retry'})
            assert tmux.pastes == []
            assert replay == {**recorded,'ruling_request_id':rid}
        finally:
            store.stop()
    asyncio.run(go())

def test_final_send_notice_exposes_delivery_and_receipt(tmp_path):
    async def go():
        store, root, advisor, _, server, _ = await _covered_send_rig(tmp_path)
        try:
            held = await server._on_send(_covered_send_msg(root,901))
            rid = held['ruling_request_id']
            await server.lane_rulings.ruling(
                {'ruling_request_id':rid,'request_id':'qa-land','ruling':'approve'},
                actor_stream_id=ADVISOR, actor_generation=advisor['session_generation'])
            body = await store.submit(lambda c:c.execute(
                'SELECT body FROM v2_outbound_notices WHERE notice_id=?',
                ('assistant-lane-ruling-result:'+rid,)).fetchone()[0])
            outcome = json.loads(body.split('] ',1)[1])['outcome']
            assert outcome.get('delivery') == 'landed' and outcome.get('receipt_id')
        finally:
            store.stop()
    asyncio.run(go())


def test_fd_self_send_and_send_to_protected_assistant_seat_are_not_held(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")
    async def go():
        store, _root, _advisor, desk, server, tmux = await _covered_send_rig(tmp_path)
        try:
            desk_id = "localhost:covered-target"
            await store.update_session("localhost", "covered-target", assigned_spec_id="")
            await server.sessions.open("localhost", "protected", provider="claude", role="assistant")
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "fixture-chat:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": desk_id,
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": desk["session_generation"],
                "PENTACLE_ASSISTANT_AUTHORITY_STREAM_ID": ADVISOR,
            })
            server.assistant_composite = AssistantComposite(store, config=config)
            auth = {"token_verified": True, "stream_id": desk_id,
                    "session_generation": desk["session_generation"]}
            for target, key in ((desk_id, 80), ("localhost:protected", 81)):
                result = await server._on_send({"type": "send", "to_stream_id": target, "msg_id": key,
                    "request_id": f"self-control-{key}", "text": f"REPORT daily-retro control {key}",
                    "from_stream_id": desk_id, "_auth_context": auth})
                assert result["delivery"] == "landed"
            assert len(tmux.pastes) == 2
            assert await store.submit(lambda c: c.execute(
                "SELECT count(*) FROM v2_assistant_lane_rulings WHERE action='send'").fetchone()[0]) == 0
            # The base version has no covered rows; this continuation exercises
            # role changes only once the additive column exists.
            columns = await store.submit(lambda c: {r[1] for r in c.execute("PRAGMA table_info(v2_assistant_lane_rulings)")})
            if "covered" not in columns:
                return
            await server.sessions.open("localhost", "pending-role", provider="claude", role="worker",
                                       assigned_spec_id="spec_demo__linked")
            msg = {"type": "send", "to_stream_id": "localhost:pending-role", "msg_id": 82,
                   "request_id": "before-role-change", "text": "Commission held before role change",
                   "from_stream_id": desk_id, "_auth_context": auth}
            held = await server._on_send(msg)
            assert held["reason"] == "pending_ruling" and len(tmux.pastes) == 2
            await store.update_session("localhost", "pending-role", role="assistant")
            retried = await server._on_send({**msg, "request_id": "after-role-change"})
            assert retried["ruling_request_id"] == held["ruling_request_id"]
            assert retried["reason"] == "pending_ruling" and len(tmux.pastes) == 2
            typed_retry = await server._on_send({**msg, "request_id": "after-typed-change",
                                                 "qa_spec_id": "spec_demo__linked"})
            assert typed_retry["ruling_request_id"] == held["ruling_request_id"] and len(tmux.pastes) == 2
        finally:
            store.stop()
    asyncio.run(go())


def test_completed_same_key_spawn_returns_recorded_outcome_after_assignment_removal():
    async def go():
        store = Store(":memory:"); store.start()
        try:
            root, advisor, server, spawned = await _rulings_rig(store, spawnctl=LinkCheckingSpawn())
            await store.update_session("fixture-root", "primary", assigned_spec_id="spec_demo__linked")
            msg = {**_spawn_msg(root, "spawn-after-assignment-removal"), "spec_id": "spec_demo__linked"}
            held = await server._on_spawn(msg)
            rid = held["ruling_request_id"]
            await server._on_assistant_ruling({"ruling_request_id": rid, "request_id": "approve-removal-spawn",
                "ruling": "approve", "_auth_context": {"token_verified": True, "stream_id": ADVISOR,
                "session_generation": advisor["session_generation"]}})
            await store.update_session("fixture-root", "primary", assigned_spec_id="")
            async def unexpected_check(*args, **kwargs):
                raise AssertionError("retry rechecked assignment or work link")
            spawned._resolve_spec_binding = unexpected_check
            spawned._work_link_refusal = unexpected_check
            replay = await server._on_spawn({**msg, "request_id": "retry-after-removal-spawn"})
            assert replay["ruling_request_id"] == rid and len(spawned.calls) == 1
        finally:
            store.stop()
    asyncio.run(go())


# -- FD swaps: advisor independence and superseded FD requests (spec 2026-11) --

async def _fd_swap(env, *, same_stream=False):
    """Front-desk mode, then a real binding transition away from the requester."""
    from test_approved_close_retry import HOST as JHOST
    composite = env.server.assistant_composite
    env.sessions.assistant.front_desk = composite
    if same_stream:  # restore: same stream id, new generation is a new FD principal
        await env.store.open_session(JHOST, "primary", provider="codex", role="lead", pane_status="pane_alive",
                                     bootstrap_state="ready")
        target = f"{JHOST}:primary"
    else:
        await env.store.open_session(JHOST, "desk-b", provider="codex", role="lead", pane_status="pane_alive",
                                     bootstrap_state="ready")
        target = f"{JHOST}:desk-b"
    row = await env.store.fetch_session(*target.split(":", 1))
    await env.store.recover_assistant_binding(name=composite.env_config.name, target_stream_id=target,
                                              target_generation=row["session_generation"])
    await composite.load_binding()
    return target, row["session_generation"]


@pytest.mark.parametrize("same_stream", [False, True])
def test_unexecuted_fd_ruling_is_superseded_once_after_fd_change(same_stream):
    from test_approved_close_retry import journey
    async def go():
        async with journey() as env:
            env.sessions.assistant.front_desk = env.server.assistant_composite
            pending = await env.request()
            assert pending["type"] == "close.pending_ruling"
            current, generation = await _fd_swap(env, same_stream=same_stream)
            env.tmux.text = "ready\n"
            await env.approve()
            await env.rulings.tick()
            row = await env.row()
            assert row["state"] == "release_blocked", row
            assert json.loads(row["outcome_json"])["error"] == "requester_superseded"
            assert env.tmux.kills == 0
            await env.rulings.tick()
            rid = row["ruling_request_id"]
            ids = await env.store.submit(lambda c: [r[0] for r in c.execute(
                "SELECT notice_id FROM v2_outbound_notices WHERE kind='assistant_lane_ruling_result' "
                "AND body LIKE ?", (f"%{rid}%",))])
            assert ids == [f"assistant-lane-ruling-result:{rid}"]
            # The one result notice is claimed for the current front desk.
            await env.store.claim_outbound_notice(ids[0], owner="fixture", lease_s=5, force=True)
            notice = await env.store.submit(lambda c: dict(c.execute(
                "SELECT recipient_stream_id, metadata FROM v2_outbound_notices WHERE notice_id=?",
                (ids[0],)).fetchone()))
            assert (notice["recipient_stream_id"], json.loads(notice["metadata"])["authority_generation"]) == (
                current, generation)
    asyncio.run(go())


@pytest.mark.parametrize("selected,expected", [("former_fd", "same_primary"), ("advisor", "ready")])
def test_same_primary_advisor_follows_binding_and_independent_advisor_stays(selected, expected):
    from test_approved_close_retry import ROOT as JROOT, ADVISOR as JADVISOR, journey
    async def go():
        async with journey() as env:
            await env.store.put("assistant.authority.stream_id", JROOT if selected == "former_fd" else JADVISOR)
            current, generation = await _fd_swap(env)
            binding = await env.rulings.binding()
            assert binding["state"] == expected
            if expected == "same_primary":
                assert (binding["stream_id"], binding["generation"]) == (current, generation)
            else:
                assert binding["stream_id"] == JADVISOR
    asyncio.run(go())


from test_work_lane_assignment import env as admission_env


async def admission_rig(env, **kwargs):
    from test_work_lane_assignment import front_desk, seat, HOST
    ctl, sessions, tmux, caller, home, target, composite = await front_desk(env, **kwargs)
    advisor = await seat(env.store, "advisor")
    await env.store.update_session(HOST, "advisor", pane_status="pane_alive")
    server = assemble_server(store=env.store, sessions=sessions, spawnctl=ctl, local_host=HOST)
    server.assistant_composite = composite
    return server, ctl, tmux, caller, advisor, home, target


async def approve_admission(server, pending, advisor):
    return await server._on_assistant_ruling({
        "request_id": "approve-" + pending["ruling_request_id"],
        "ruling_request_id": pending["ruling_request_id"], "ruling": "approve",
        "_auth_context": {"token_verified": True, "stream_id": advisor[0], "session_generation": advisor[1]},
    })


@pytest.mark.asyncio
async def test_front_desk_opens_two_visible_standby_chats_from_public_recipe(
    admission_env, tmp_path, monkeypatch, caplog,
):
    await _exercise_standby_spawn(admission_env, tmp_path, monkeypatch, caplog, "parented")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["top_level", "lead", "worker", "unauthenticated", "stale", "cap", "cutoff_hold"])
async def test_front_desk_explicit_account_on_top_level_spawn(admission_env, tmp_path, monkeypatch, caplog, mode):
    await _exercise_standby_spawn(admission_env, tmp_path, monkeypatch, caplog, mode)


async def _exercise_standby_spawn(
    admission_env, tmp_path, monkeypatch, caplog, mode,
):
    import hashlib
    import logging
    import os
    import shlex
    import sys
    from pathlib import Path

    import test_spawn_wip_cap
    from account_runtime import AccountRuntime
    from comms import Comms
    from launch import local_machine
    from provider_cli_fixtures import seed_pin
    from store import STREAM_TOKEN_HASH_VERSION, effective_assignment
    from test_account_pool_control import OPERATOR, setter
    from test_account_rotation import NOW, binding, observation
    from test_provider_cli_pin import artifact_executor
    from test_work_lane_assignment import seat

    caplog.set_level(logging.INFO)

    class StandbyPanes(test_spawn_wip_cap.CountingTmux):
        def __init__(self):
            super().__init__()
            self.panes = {}
            self.nonces = {}
            self.staged = {}

        async def stage_text(self, path, data):
            self.staged[path] = data

        async def pretrust_codex_cwd(self, cwd, **kwargs):
            assert cwd == str(tmp_path)

        async def new_session(self, name, command, cwd=None, env=None):
            await super().new_session(name, command, cwd=cwd, env=env)
            self.panes[name] = []
            self.nonces[name] = env["PENTACLE_SPAWN_NONCE"]

        async def run(self, *args, **kwargs):
            if args[0] == "show-environment":
                name = args[2].removeprefix("=").removesuffix(":")
                return 0, f"PENTACLE_SPAWN_NONCE={self.nonces[name]}\n"
            return await super().run(*args, **kwargs)

        async def capture(self, name):
            history = "".join(f"› {text}\n• Acknowledged.\n" for text in self.panes[name])
            return f"OpenAI Codex (v0.160.0)\nmodel: gpt-6.3-astra high\n{history}› \n  ? for shortcuts"

        async def paste(self, name, text):
            self.panes[name].append(text)

    monkeypatch.setattr(test_spawn_wip_cap, "CountingTmux", StandbyPanes)
    monkeypatch.setenv("HOME", str(tmp_path))
    server, ctl, tmux, fd, advisor, home, _ = await admission_rig(admission_env, linked=False)
    host, fd_name = fd[0].split(":")
    store = admission_env.store
    token = "fixture-front-desk-token"
    await store.grant_stream_token(host, fd_name, hashlib.sha256(token.encode()).hexdigest(),
                                   STREAM_TOKEN_HASH_VERSION)
    # Keep real launch resolution and account admission. Only the host and provider are fixtures.
    ctl.machine = local_machine(host, cwd=str(tmp_path), codex_bin="/fixture/codex")
    monkeypatch.setattr(ctl, "_resolve_launch", SpawnCtl._resolve_launch.__get__(ctl))
    server.comms = Comms(store, server.sessions, ctl, attachment_root=tmp_path / "attachments")
    accounts = AccountRuntime(store, server.sessions, policy={"enabled": True}, clock=lambda: NOW)
    accounts.attach(server, ctl, server.comms)
    def register_accounts(ledger):
        ledger.register(binding("primary", host=host))
        ledger.register(binding("example", host=host))
        ledger.set_default(host=host, provider="codex", alias="primary")

    await accounts.run(register_accounts)
    await seed_pin(accounts)
    await artifact_executor(accounts)
    if mode in {"cap", "cutoff_hold"}:
        selected = binding("example", host=host)
        await accounts.record_observation(selected, observation(selected))
        await accounts.operation(setter(pool_id="pool-example", blocked=mode == "cutoff_hold",
            _auth_context={"token_verified": True, "stream_id": fd[0], "session_generation": fd[1]}))
    pool_controls = await accounts.run(lambda ledger: ledger.readback(now=NOW))

    cli_dir = Path(__file__).resolve().parents[2] / "agent-orch"
    recipe = (cli_dir / "README.md").read_text().split("### Open an operator standby chat", 1)[1]
    executable, *args = shlex.split(recipe.split("```sh\n", 1)[1].split("```", 1)[0])
    assert executable == "agent-orch"
    if mode != "parented":
        args.append("--top-level")
    server.binds, server.port = ["127.0.0.1"], 0
    port = await server.bind()
    env = {
        "PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": str(cli_dir),
        "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{port}", "AGENT_ORCH_TOKEN": "",
        "AGENT_ORCH_HOST_ID": host, "AGENT_ORCH_STREAM_ID": fd[0], "AGENT_ORCH_STREAM_TOKEN": token,
        "AGENT_ORCH_MEMORY_REPO": str(admission_env.root), "AGENT_ORCH_RUNTIME_DIR": str(tmp_path / "cli"),
    }
    if mode in {"lead", "worker"}:
        peer, _ = await seat(store, mode, home, assigned=home, role=mode, visibility="hidden")
        peer_host, peer_name = peer.split(":")
        token = "fixture-peer-token"
        assert await store.grant_stream_token(peer_host, peer_name, hashlib.sha256(token.encode()).hexdigest(),
                                              STREAM_TOKEN_HASH_VERSION) == "ok"
        env.update(AGENT_ORCH_STREAM_ID=peer, AGENT_ORCH_STREAM_TOKEN=token)
        args.extend(("--spec-id", home))
    if mode == "unauthenticated":
        env.pop("AGENT_ORCH_STREAM_TOKEN")
        env.pop("AGENT_ORCH_STREAM_ID")
    if mode == "stale":
        await store.mark_closed(host, fd_name, closed_at="2026-01-01T00:00:00Z",
                                pane_status="pane_gone", expected_generation=fd[1])
        successor = await store.open_session(host, fd_name, provider="codex")
        assert successor["session_generation"] != fd[1]

    async def cli(*argv, expected_exit=0):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "agent_orch.cli", *argv, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), 20)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        assert token.encode() not in stdout + stderr
        assert proc.returncode == expected_exit, (stdout, stderr)
        return json.loads(stdout)

    try:
        first = await cli(*args, expected_exit=1)
        if mode in {"lead", "worker", "unauthenticated", "stale"}:
            assert first["error_code"] == "account_control_unauthorized", first
            assert tmux.created == 0
            return
        assert first["type"] == "spawn.pending_ruling", first
        if mode in {"cap", "cutoff_hold"}:
            await approve_admission(server, first, advisor)
            ruling = await server.lane_rulings._fetch(first["ruling_request_id"])
            assert ruling["state"] == "release_blocked", ruling["outcome_json"]
            outcome = json.loads(ruling["outcome_json"])
            expected = "account_pool_cap_reached" if mode == "cap" else "account_pool_blocked"
            assert outcome["error"] == expected, outcome
            assert outcome["error_code"] == expected
            assert "Use an allowed account." in outcome["error_detail"]
            assert tmux.created == 0
            assert await accounts.run(lambda ledger: ledger.readback(now=NOW)) == pool_controls
            return
        retry = await cli(*args, expected_exit=1)
        second_args = args.copy()
        second_args[args.index("--idempotency-key") + 1] = "request-example-chat-2"
        second = await cli(*second_args, expected_exit=1)
        assert first["type"] == retry["type"] == second["type"] == "spawn.pending_ruling"
        for field in ("ruling_request_id", "stream_id"):
            assert first[field] == retry[field] != second[field]
        assert tmux.created == 0

        for count, pending in enumerate((first, second), 1):
            stream_id = pending["stream_id"]
            ruling = await server.lane_rulings._fetch(pending["ruling_request_id"])
            intent = json.loads(ruling["intent_json"])
            assert intent["assignment_exempt"] == "promptless"
            assert intent["objective"] == "Stand by for operator input"
            assert not ctl._prompt_requested(intent)
            approved = await approve_admission(server, pending, advisor)
            assert approved["state"] == "done", approved
            async with asyncio.timeout(15):
                while True:
                    inspected = await cli("inspect", stream_id, "--json")
                    session = inspected["session"]
                    if session["bootstrap_state"] != "starting":
                        break
                    await asyncio.sleep(0.05)
            assert inspected["stream_id"] == stream_id
            assert (session["status"], session["bootstrap_state"], session["visibility"]) == ("open", "ready", "default")
            assert (session["provider"], session["effective_model"], session["effective_effort"]) == (
                "codex", "gpt-6.3-astra", "high")
            assert session["account_binding"]["alias"] == "example"
            expected_parent = fd[0] if mode == "parented" else None
            assert session.get("parent_stream_id") == expected_parent
            assert session["role"] is None
            assert effective_assignment(session) is None
            assert tmux.created == count
        assert await accounts.run(lambda ledger: ledger.readback(now=NOW)) == pool_controls
        assert not any(tmux.panes.values())
        with pytest.raises(VerbError) as refused:
            await server._on_send({"stream_id": first["stream_id"], "message": "Investigate the issue",
                                   "request_id": "first-desk-input", "msg_id": 481,
                                   "_auth_context": {"stream_id": fd[0], "session_generation": fd[1],
                                                     "token_verified": True}})
        assert refused.value.code in ("home_work_requires_thread", "work_assignment_required")
        assert not any(tmux.panes.values())
        message = "Hello from the operator"
        reply = await server._on_send({"stream_id": first["stream_id"], "message": message,
                                       "request_id": "first-operator-input", "_auth_context": OPERATOR})
        assert reply["submission_confirmed"] is True, reply
        assert tmux.panes[first["stream_id"].split(":")[1]] == [message]
        assert not tmux.panes[second["stream_id"].split(":")[1]]
    finally:
        await server.lane_rulings.stop()
        await server.close()
        assert token not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("exemption", ["planner", "promptless"])
async def test_admission_exemption_survives_held_retry_and_release(admission_env, exemption):
    from test_work_lane_assignment import agent, HOST
    from store import UNASSIGNED, effective_assignment
    from store_work_lanes import _assigned_seats_conn
    e = admission_env
    # The earlier assignment exemption remains available with Home routing explicitly off.
    await e.store.put("thread.home.route.mode", "off")
    server, _, tmux, caller, advisor, home, target = await admission_rig(e)
    msg = agent(caller, key="exempt", name="exempt", role="planner" if exemption == "planner" else "worker")
    if exemption == "promptless":
        msg.pop("command")
    msg.update(provider="codex", model="gpt-6-luna", effort="low")
    try:
        pending = await server._on_spawn(msg)
        row = await server.lane_rulings._fetch(pending["ruling_request_id"])
        stored = json.loads(row["intent_json"])
        packet = json.loads(stored["_ruling_packet"].split("\n", 1)[1])
        assert stored["assignment_exempt"] == exemption
        assert packet["exempt"] == exemption and packet["work_item"] is None
        assert all(packet["brief"][key] == msg[key] for key in ("objective", "role", "provider", "model", "effort"))
        assert tmux.created == 0
        # Mutable parent assignment and forged caller keys cannot change frozen admission.
        await e.store.update_session(HOST, "front-desk", assigned_spec_id=target)
        again = await server._on_spawn({**msg, "assignment_exempt": "forged"})
        assert again["ruling_request_id"] == pending["ruling_request_id"]
        approved = await approve_admission(server, pending, advisor)
        assert approved["state"] == "done", approved
        child = await e.store.fetch_session(HOST, "exempt")
        assert child["assigned_spec_id"] == UNASSIGNED and effective_assignment(child) is None
        assert child["usage"]["attribution"]["spec_id"] == home
        assigned = await e.store.submit(lambda conn: _assigned_seats_conn(conn, [home, target]))
        assert HOST + ":exempt" not in {row["stream_id"] for row in assigned}
        assert (await server._on_spawn(msg))["ruling_request_id"] == pending["ruling_request_id"]
        assert tmux.created == 1
    finally:
        await server.lane_rulings.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("case,code", [("implicit", "work_assignment_required"),
    ("unlaned", "work_lane_membership_required"), ("small", "work_small_item_limit")])
async def test_admission_refusals_are_spec_corrections_without_ruling(admission_env, case, code):
    from test_work_lane_assignment import agent, seat
    e = admission_env
    server, _, tmux, caller, _, _, target = await admission_rig(e, small=case == "small", linked=case != "unlaned")
    if case == "small":
        await seat(e.store, "already-used", target, assigned=target)
    try:
        with pytest.raises(VerbError) as exc:
            await server._on_spawn(agent(caller, key="refused", spec=None if case == "implicit" else target))
        assert exc.value.code == "spawn_preflight_failed"
        assert [(x["field"], x["code"]) for x in exc.value.extra["errors"]] == [("spec_id", code)]
        assert await e.store.submit(lambda conn: conn.execute("SELECT count(*) FROM v2_assistant_lane_rulings").fetchone()[0]) == 0
        assert tmux.created == 0
    finally:
        await server.lane_rulings.stop()


@pytest.mark.asyncio
async def test_admission_packet_and_membership_are_frozen_until_release(admission_env):
    from test_work_lane_assignment import agent, HOST
    e = admission_env
    server, _, tmux, caller, advisor, _, target = await admission_rig(e)
    try:
        pending = await server._on_spawn(agent(caller, key="linked", spec=target))
        row = await server.lane_rulings._fetch(pending["ruling_request_id"])
        packet = json.loads(json.loads(row["intent_json"])["_ruling_packet"].split("\n", 1)[1])
        assert packet["work_item"]["lane_titles"] == ["Fixture lane"]
        assert packet["work_item"]["small"] is False
        assert "exempt" not in packet
        await e.store.submit(lambda conn: conn.execute("UPDATE v2_assistant_composite_lanes SET members_json='[]'"))
        assert (await approve_admission(server, pending, advisor))["state"] == "done"
        assert (await e.store.fetch_session(HOST, "child"))["assigned_spec_id"] == target
        assert tmux.created == 1
    finally:
        await server.lane_rulings.stop()


@pytest.mark.asyncio
async def test_admission_two_approved_small_requests_launch_only_one_seat(admission_env):
    from test_work_lane_assignment import agent
    e = admission_env
    server, _, tmux, caller, advisor, _, target = await admission_rig(e, small=True)
    try:
        first = await server._on_spawn(agent(caller, key="small-first", name="small-first", spec=target))
        second = await server._on_spawn(agent(caller, key="small-second", name="small-second", spec=target))
        assert (await approve_admission(server, first, advisor))["state"] == "done"
        assert (await approve_admission(server, second, advisor))["state"] == "release_blocked"
        row = await server.lane_rulings._fetch(second["ruling_request_id"])
        assert "work_small_item_limit" in row["outcome_json"]
        assert tmux.created == 1
    finally:
        await server.lane_rulings.stop()


@pytest.mark.asyncio
async def test_admission_release_blocked_exemption_retry_is_frozen(admission_env):
    from test_work_lane_assignment import agent, HOST
    from store import UNASSIGNED
    e = admission_env
    # The earlier assignment exemption remains available with Home routing explicitly off.
    await e.store.put("thread.home.route.mode", "off")
    server, ctl, tmux, caller, advisor, _, target = await admission_rig(e)
    msg = agent(caller, key="blocked-planner", name="blocked-planner", role="planner")
    original = ctl._resolve_launch
    async def blocked(*args, **kwargs):
        raise VerbError("fixture_launch_blocked", "Synthetic launch resource unavailable")
    try:
        pending = await server._on_spawn(msg)
        e.monkeypatch.setattr(ctl, "_resolve_launch", blocked)
        assert (await approve_admission(server, pending, advisor))["state"] == "release_blocked"
        await e.store.update_session(HOST, "front-desk", assigned_spec_id=target,
            spec_ids=[target], spec_binding_provenance=[{"spec_id": target, "provenance": "spawn_explicit",
                "granting_principal": "operator", "granted_at": "2026-11-01T00:00:00Z"}])
        e.monkeypatch.setattr(ctl, "_resolve_launch", original)
        again = await server._on_spawn({**msg, "assignment_exempt": "forged"})
        assert again["ruling_request_id"] == pending["ruling_request_id"]
        assert (await e.store.fetch_session(HOST, "blocked-planner"))["assigned_spec_id"] == UNASSIGNED
        assert tmux.created == 1
    finally:
        await server.lane_rulings.stop()


@pytest.mark.asyncio
async def test_admission_legacy_held_request_without_exemption_key_is_unchanged(admission_env):
    from test_work_lane_assignment import agent, HOST
    e = admission_env
    # The earlier assignment exemption remains available with Home routing explicitly off.
    await e.store.put("thread.home.route.mode", "off")
    server, _, _, caller, advisor, home, _ = await admission_rig(e)
    msg = agent(caller, key="legacy-planner", name="legacy-planner", role="planner")
    try:
        # Seed the previously admitted wire intent, with no daemon exemption
        # key. Production retry/release must consume it without rewriting it.
        legacy = server.lane_rulings._safe_intent(msg)
        legacy["request_id"] = msg["idempotency_key"]
        pending = await server.lane_rulings._create(
            action="spawn", key="spawn:legacy-planner", intent=legacy,
            requester=caller[0], requester_generation=caller[1],
            binding=await server.lane_rulings.binding(), target=HOST + ":legacy-planner",
            target_generation="", covered=True, work_item={"spec_id": home}, brief_text="")
        assert (await server._on_spawn({**msg, "assignment_exempt": "planner"}))["ruling_request_id"] == pending["ruling_request_id"]
        assert (await approve_admission(server, pending, advisor))["state"] == "done"
        assert (await e.store.fetch_session(HOST, "legacy-planner"))["assigned_spec_id"] == home
    finally:
        await server.lane_rulings.stop()


@pytest.mark.asyncio
async def test_admission_explicit_planner_packet_has_item_and_no_exemption(admission_env):
    from test_work_lane_assignment import agent
    e = admission_env
    server, _, _, caller, _, _, target = await admission_rig(e)
    try:
        pending = await server._on_spawn(agent(caller, key="explicit-planner", spec=target, role="planner",
                                              assignment_exempt="forged"))
        row = await server.lane_rulings._fetch(pending["ruling_request_id"])
        stored = json.loads(row["intent_json"])
        packet = json.loads(stored["_ruling_packet"].split("\n", 1)[1])
        assert "assignment_exempt" not in stored
        assert "exempt" not in packet and packet["work_item"]["spec_id"] == target
    finally:
        await server.lane_rulings.stop()


async def _overdue_pass_rig(store, tmp_path, monkeypatch):
    root, _, server, _ = await _rulings_rig(store, spawnctl=LinkCheckingSpawn())
    rulings = server.lane_rulings
    held = await server._on_spawn(_spawn_msg(root, "overdue-unchanged"))
    await rulings.stop()
    rid = held["ruling_request_id"]
    await store.submit(lambda c: c.execute(
        "UPDATE v2_assistant_lane_rulings SET deadline=0 WHERE ruling_request_id=?", (rid,)))
    await rulings.tick(periodic=True)
    roles = []
    enqueue = rulings._enqueue_overdue_notice_conn
    def observe(conn, request, now, role):
        if not conn.execute("PRAGMA query_only").fetchone()[0]:
            roles.append(role)
        return enqueue(conn, request, now, role)
    monkeypatch.setattr(rulings, "_enqueue_overdue_notice_conn", observe)
    return rulings, rid, roles


async def _overdue_rows(store, rid):
    return await store.submit(lambda c: {r[0]: r[1] for r in c.execute(
        "SELECT notice_id, body FROM v2_outbound_notices WHERE notice_id LIKE ? AND notice_id LIKE '%overdue%'",
        ("%" + rid + "%",))})


def test_unchanged_periodic_pass_skips_overdue_writer_callbacks(tmp_path, monkeypatch, ruling_spec_root):
    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            rulings, rid, roles = await _overdue_pass_rig(store, tmp_path, monkeypatch)
            before = await _overdue_rows(store, rid)
            assert len(before) == 2
            await rulings.tick(periodic=True)
            assert roles == [], f"unchanged overdue writer callbacks: {roles}"
            assert await _overdue_rows(store, rid) == before
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("change", ["missing_requester", "reader_error"])
def test_changed_or_unknown_overdue_pass_runs_both_writers_in_order(tmp_path, monkeypatch, ruling_spec_root, change):
    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            rulings, rid, roles = await _overdue_pass_rig(store, tmp_path, monkeypatch)
            before = await _overdue_rows(store, rid)
            if change == "missing_requester":
                await store.submit(lambda c: c.execute(
                    "DELETE FROM v2_outbound_notices WHERE notice_id=?", ("assistant-lane-ruling-overdue:" + rid,)))
            else:
                async def broken(fn, **_kw):
                    raise RuntimeError("reader down")
                monkeypatch.setattr(store, "read_feature", broken)
            await rulings.tick(periodic=True)
            assert roles == ["authority", "requester"]
            assert await _overdue_rows(store, rid) == before
        finally:
            store.stop()
    asyncio.run(run())


def test_overdue_requester_conflict_keeps_the_authority_reminder(tmp_path, monkeypatch, ruling_spec_root):
    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            rulings, rid, roles = await _overdue_pass_rig(store, tmp_path, monkeypatch)
            authority = next(k for k in await _overdue_rows(store, rid) if ":overdue:" in k)
            await store.submit(lambda c: c.execute(
                "DELETE FROM v2_outbound_notices WHERE notice_id=?", (authority,)))
            await store.submit(lambda c: c.execute(
                "UPDATE v2_outbound_notices SET payload_digest='changed' WHERE notice_id=?",
                ("assistant-lane-ruling-overdue:" + rid,)))
            with pytest.raises(ValueError, match="outbound_notice_conflict"):
                await rulings.tick(periodic=True)
            assert roles == ["authority", "requester"]
            assert authority in await _overdue_rows(store, rid)
        finally:
            store.stop()
    asyncio.run(run())


def test_overdue_writer_rechecks_a_ruling_settled_after_the_read(tmp_path, monkeypatch, ruling_spec_root):
    async def run():
        store = Store(str(tmp_path / "sessions.db"))
        store.start()
        try:
            rulings, rid, roles = await _overdue_pass_rig(store, tmp_path, monkeypatch)
            requester = "assistant-lane-ruling-overdue:" + rid
            await store.submit(lambda c: c.execute("DELETE FROM v2_outbound_notices WHERE notice_id=?", (requester,)))
            read = store.read_feature
            async def settle_after(fn, **kw):
                result = await read(fn, **kw)
                if "_overdue_unchanged" in fn.__qualname__:
                    await store.submit(lambda c: c.execute(
                        "UPDATE v2_assistant_lane_rulings SET state='done' WHERE ruling_request_id=?", (rid,)))
                return result
            monkeypatch.setattr(store, "read_feature", settle_after)
            await rulings.tick(periodic=True)
            assert roles == ["authority", "requester"]
            assert requester not in await _overdue_rows(store, rid)
        finally:
            store.stop()
    asyncio.run(run())
