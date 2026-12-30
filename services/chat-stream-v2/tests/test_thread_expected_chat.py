"""A message written in a thread reaches that thread's registered agent, or nobody."""
import ast
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from types import SimpleNamespace

import pytest

from main import assemble_server
import module_paths
from sessions import VerbError, input_begun
from smoke.test_connection_logging_socket import _connection
from store import STREAM_TOKEN_HASH_VERSION
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run as run_desk
from test_remote_rpc_admission import Peer
from test_send_semantics import PNG, SHA
from test_thread_answer import seat
from test_thread_brief import LANE
from test_thread_record import opened, rpc
from test_thread_spawn import clients, enable, install_transcript, operator, prepare, _run
from tmux_transport import Tmux, press_escape

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
WORDS = "For this thread only"
PHOTO = [{"key": SHA, "sha256": SHA, "mime": "image/png", "size": len(PNG)}]


@asynccontextmanager
async def thread(h, tmp_path, monkeypatch):
    """One thread whose registered Chat is SEAT_B, and the operator's client."""
    _, h.filing = await prepare(h)
    await enable(h)
    await rpc(h, "setting.set", name="thread.evolution.writes", value="off")

    def place_lane(conn):
        with conn:
            conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                         (h.ledger.composite_stream, LANE))
    await h.store.submit(place_lane)
    h.desk = seat(h, SEAT_A)
    h.thread = await opened(h)
    h.binding = dict(stream_id=SEAT_B, generation=h.gen[SEAT_B])
    await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=SEAT_B)
    await rpc(h, "thread.file", h.desk, thread_id=h.thread, home_lane=LANE, expected_filing=0, register_chat=h.binding)
    async with clients(h, tmp_path) as devices:
        async with operator(h, devices[1][1]) as client:
            install_transcript(h, monkeypatch)
            h.client = client
            yield


async def lead(h, stream):
    if stream is None:
        await rpc(h, "thread.lead.clear", h.desk, thread_id=h.thread)
    else:
        await rpc(h, "thread.lead.set", h.desk, thread_id=h.thread, stream=stream)


async def send(h, key="r", *, expected=True, **fields):
    fields.setdefault("text", WORDS)
    chat = {"expected_chat": dict(thread_id=h.thread, generation=h.binding["generation"])} if expected else {}
    return await h.client.rpc("send", **{**dict(to_stream_id=SEAT_B, request_id=key, optimistic_id=key), **chat, **fields})


async def inside(h):
    await h.filing.tick()
    page = await h.client.rpc("thread_ledger.timeline", thread=h.thread, full=True)
    return sum(row["subject_kind"] == "direct_message" for row in page["entries"])


def inputs(h):
    return h.inputs_at(SEAT_B), h.inputs_at(SENDER)


@pytest.mark.parametrize("change", ["none", "changed", "cleared", "finished"])
def test_only_the_registered_chat_takes_the_message(tmp_path, monkeypatch, change):
    async def journey(h):
        async with thread(h, tmp_path, monkeypatch):
            if change == "finished":
                from test_thread_wake import decide
                await decide(h, h.thread, "finish", "done", evidence="Complete")
            elif change != "none":
                await lead(h, SENDER if change == "changed" else None)
            sent = await send(h)
            if change == "none":
                assert sent.get("delivery") == "landed", sent
                assert inputs(h) == (1, 0) and await inside(h) == 1
            else:
                assert (sent["type"], sent["error_code"]) == ("send.error", "thread_chat_stale"), sent
                assert inputs(h) == (0, 0) and await inside(h) == 0

    _run(tmp_path, journey, front_desk=True)


def test_a_returned_lead_takes_the_message_in_the_thread(tmp_path, monkeypatch):
    async def journey(h):
        async with thread(h, tmp_path, monkeypatch):
            await lead(h, SENDER)
            await lead(h, SEAT_B)
            sent = await send(h)
            assert sent.get("delivery") == "landed" and inputs(h) == (1, 0), sent
            assert await inside(h) == 1

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("expected", [True, False])
@pytest.mark.parametrize("change", [SENDER, None])
@pytest.mark.parametrize("photo", [False, True])
def test_a_repeat_after_a_new_lead_returns_the_first_receipt(tmp_path, monkeypatch, expected, change, photo):
    async def journey(h):
        fields = {"attachments": PHOTO} if photo else {}
        async with thread(h, tmp_path, monkeypatch):
            first = await send(h, expected=expected, **fields)
            assert first.get("delivery") == "landed", first
            before = await inside(h)
            await lead(h, change)
            again = await send(h, expected=expected, **fields)
            assert again.get("receipt_id") == first["receipt_id"] and again["coalesced"] is True, again
            assert again["delivery"] == "landed" and again["to_stream_id"] == SEAT_B
            assert inputs(h) == (1, 0) and await inside(h) == before
            # Other words or another thread under the same ID are no repeat.
            for other in ({"text": "Other words"}, {"expected_chat": dict(thread_id="thr-" + "9" * 32,
                                                                         generation=h.binding["generation"])}):
                wrong = await send(h, **{**fields, **other})
                assert wrong["type"] == "send.error" and inputs(h) == (1, 0), wrong

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("kind", ["photo", "voice"])
def test_a_lead_changed_while_the_service_prepares_the_message(tmp_path, monkeypatch, kind):
    async def journey(h):
        async with thread(h, tmp_path, monkeypatch):
            name = "stage_attachments" if kind == "photo" else "_prepare_send_plan"
            prepared = getattr(h.comms, name)

            async def slow(*args, **options):
                result = await prepared(*args, **options)
                await lead(h, SENDER)
                return result
            with monkeypatch.context() as preparing:
                preparing.setattr(h.comms, name, slow)
                sent = await send(h, **({"attachments": PHOTO} if kind == "photo" else {"meta": {"voice": {"duration_s": 2}}}))
            assert "thread_chat_stale" in (sent.get("error_code"), sent.get("reason")), sent
            assert sent.get("delivery") in (None, "not_landed") and inputs(h) == (0, 0)
            # Not landed is no answer: the repeat passes the check like a new message.
            assert (await send(h)).get("error_code") == "thread_chat_stale" and inputs(h) == (0, 0)
            if kind == "photo":
                # Only the verified cache entry survives, never a partial transfer.
                root = h.comms.attachment_materializer.root
                cached = root / f"{SHA}.png"
                assert list(root.iterdir()) == [cached] and cached.read_bytes() == PNG
                await lead(h, SEAT_B)
                delivered = await send(h, key="current", attachments=PHOTO)
                assert delivered.get("delivery") == "landed" and inputs(h) == (1, 0)
                assert list(root.iterdir()) == [cached]

    _run(tmp_path, journey, front_desk=True)


def test_the_registered_chat_of_one_thread_takes_no_message_for_another(tmp_path, monkeypatch):
    async def journey(h):
        async with thread(h, tmp_path, monkeypatch):
            other = await opened(h, "Another thread")
            # The registry gives a session one thread to lead; a page can still name the wrong one.
            with pytest.raises(VerbError, match="thread_lead_seat_busy"):
                await rpc(h, "thread.lead.set", h.desk, thread_id=other, stream=SEAT_B)
            wrong = await send(h, expected_chat=dict(thread_id=other, generation=h.binding["generation"]))
            assert wrong.get("error_code") == "thread_chat_stale" and inputs(h) == (0, 0), wrong
            assert (await send(h, "own")).get("delivery") == "landed" and inputs(h) == (1, 0)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("value", [None, "thr", [], {}, {"thread_id": "t"}, {"thread_id": "t", "generation": 1},
                                   {"thread_id": " ", "generation": "g"},
                                   {"thread_id": "t", "generation": "g", "stream_id": "s"}])
def test_a_malformed_expectation_is_refused(tmp_path, monkeypatch, value):
    async def journey(h):
        async with thread(h, tmp_path, monkeypatch):
            sent = await send(h, expected_chat=value)
            assert sent.get("error_code") == "bad_request" and inputs(h) == (0, 0), sent

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("target", [SEAT_B, "nowhere:nobody"])
def test_only_the_operator_can_name_the_thread(tmp_path, monkeypatch, target):
    async def journey(h):
        async with thread(h, tmp_path, monkeypatch):
            with pytest.raises(VerbError) as error:
                await h.server._on_send({"to_stream_id": target, "text": WORDS, "from_stream_id": SENDER, "msg_id": 7,
                                         "request_id": "peer", "_auth_context": h.peer(),
                                         "expected_chat": dict(thread_id=h.thread, generation=h.binding["generation"])})
            assert error.value.code == "thread_chat_unauthorized" and inputs(h) == (0, 0)

    _run(tmp_path, journey, front_desk=True)


def test_without_the_field_nothing_changes(tmp_path, monkeypatch):
    async def journey(h):
        async with thread(h, tmp_path, monkeypatch):
            assert (await send(h, expected=False)).get("delivery") == "landed" and await inside(h) == 1
            await lead(h, SENDER)
            # Clients without the field still write to the session itself, as an ordinary Chat.
            assert (await send(h, "later", expected=False)).get("delivery") == "landed"
            assert inputs(h) == (2, 0) and await inside(h) == 1

    _run(tmp_path, journey, front_desk=True)


def test_the_snapshot_offers_the_field_to_those_who_may_use_it(tmp_path, monkeypatch):
    async def journey(h):
        token = "synthetic-seat-token"
        host, name = SENDER.split(":")
        await h.store.grant_stream_token(host, name, hashlib.sha256(token.encode()).hexdigest(),
                                         STREAM_TOKEN_HASH_VERSION)

        async def offered(**hello):
            async with _connection(h.server) as socket:
                return (await socket.hello(**hello))[-1]["capabilities"]

        async with clients(h, tmp_path) as devices:
            _, scoped = h.server.operator_credential_registry.issue("pentacle-mobile", scope={"stream": SEAT_B})
            for _, device in devices:
                for mode in ("full", "summary"):
                    assert (await offered(envelope=device, subscribe={"events_mode": mode}))["expected_chat_v1"] is True
            seat_token = dict(from_stream_id=SENDER, stream_token=token)
            for other in ({}, {"envelope": scoped}, seat_token, {"envelope": devices[0][1], **seat_token}):
                assert "expected_chat_v1" not in await offered(**other), other
            # Committed voice sends are added while the frame goes out; the field stays offered beside them.
            monkeypatch.setattr(h.server, "error_alerts", SimpleNamespace(finisher=object()))
            voice = await offered(envelope=devices[0][1])
            assert voice["outbound_commit_v1"] is True and voice["expected_chat_v1"] is True
            # Without the registry every send with the field is refused.
            monkeypatch.setattr(h.store, "registered_chat", None)
            assert "expected_chat_v1" not in await offered(envelope=devices[0][1])

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("code", ["host_offline", "unknown_session", "reset_blocked", "initial_prompt_pending", "bootstrap_not_ready"])
def test_a_refusal_before_input_says_so(tmp_path, monkeypatch, code):
    async def journey(h):
        async with thread(h, tmp_path, monkeypatch):
            fields = {}
            if code == "host_offline":
                async def ensure_reachable(host, what):
                    raise VerbError(code, "The computer is offline")
                monkeypatch.setattr(h.comms, "hosts", SimpleNamespace(is_local=lambda host: False, ensure_reachable=ensure_reachable))
            elif code == "unknown_session":
                fields = {"to_stream_id": SEAT_B + "-gone", "expected": False}
            else:
                changes = dict(provider="claude" if code == "bootstrap_not_ready" else "codex", bootstrap_state={
                    "bootstrap_not_ready": "starting", "initial_prompt_pending": "unproven"}.get(code, code))
                await h.store.update_session(*SEAT_B.split(":"), **changes)
                h.sessions.apply_durable(SEAT_B, **changes)
            refused = await send(h, **fields)
            assert (refused["type"], refused["error_code"], refused["phase"]) == ("send.error", code, "not_started"), refused
            assert inputs(h) == (0, 0)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("step", ["_submit_send_plan", "_coalesced_send_result"])
def test_a_failure_after_possible_input_claims_nothing(tmp_path, monkeypatch, step):
    async def journey(h):
        async with thread(h, tmp_path, monkeypatch):
            if step == "_coalesced_send_result":
                await send(h)
            original = getattr(h.comms, step)

            async def failing(*args, **options):
                await original(*args, **options)
                raise VerbError("receipt_lost", "The receipt was lost")
            monkeypatch.setattr(h.comms, step, failing)
            failed = await send(h)
            assert failed["error_code"] == "receipt_lost" and "phase" not in failed, failed
            assert inputs(h) == (1, 0)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("stored", ["next wake", "front desk"])
def test_a_failure_after_a_message_is_stored_claims_nothing(tmp_path, monkeypatch, stored):
    async def body(h):
        async def lost(*args, **options):
            raise VerbError("receipt_lost", "The receipt was lost")

        async def handler(msg):
            if stored == "next wake":
                return await h.send(request_id="r", _auth_context=h.peer(
                    operator_authenticated=True, operator_principal="agent:" + SENDER,
                    operator_authority_source="stream_token"))
            await h.composite.accept_input({"message": WORDS, "msg_id": "r", "request_id": "r"})
            await lost()
        monkeypatch.setattr(h.comms, "_send_result", lost)
        h.server.handlers["send"] = handler
        failed, = await h.server._dispatch(json.dumps({"type": "send", "request_id": "r"}))
        assert failed["error_code"] == "receipt_lost" and "phase" not in failed, failed
        assert len(await h.holds()) == (stored == "next wake")

    run_desk(tmp_path, body, digest=stored == "next wake")


@pytest.mark.parametrize("way, types", [
    (lambda tmux: tmux.paste("seat", WORDS), True),
    (lambda tmux: tmux.send_enter("seat"), True),
    (lambda tmux: press_escape(tmux, "seat"), True),
    (lambda tmux: tmux.run("send-keys", "-t", "=seat:", "C-x", "C-s"), True),
    (lambda tmux: tmux.run("send-keys", "-t", "=seat:", "-X", "cancel"), False),
    (lambda tmux: tmux.run("load-buffer", "-b", "b", "/dev/null"), False),
    (lambda tmux: tmux.run("capture-pane", "-p", "-t", "=seat:"), False),
], ids=["paste", "enter", "escape", "keys", "leave-copy-mode", "load", "read"])
def test_every_way_to_type_says_that_input_begins(monkeypatch, way, types):
    async def run():
        begun = []
        input_begun.set(begun)

        async def process(*argv, **options):
            async def communicate(stdin=None):
                return b"0", None
            if "paste-buffer" in argv or "send-keys" in argv:
                assert bool(begun) is types, argv
            return SimpleNamespace(returncode=0, communicate=communicate)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", process)
        await way(Tmux())
        assert bool(begun) is types
    asyncio.run(run())


def test_nothing_types_past_the_one_transport():
    """Tmux.run marks the input. A typing command anywhere else must be handed to it."""
    past = []
    for folder in module_paths.DIRECTORIES:
        for path in (module_paths.ROOT / folder).glob("*.py"):
            if path.name == "tmux_transport.py":
                continue
            tree = ast.parse(path.read_text())
            handed = {id(node.args[0]) for node in ast.walk(tree) if isinstance(node, ast.Call) and node.args
                      and isinstance(node.func, ast.Attribute) and node.func.attr == "run"
                      and isinstance(node.func.value, ast.Name) and node.func.value.id == "tmux"}
            past += [f"{path.name}:{node.lineno}" for node in ast.walk(tree) if isinstance(node, ast.Constant)
                     and node.value in ("send-keys", "paste-buffer") and id(node) not in handed]
    assert past == []


@pytest.mark.parametrize("trust, named", [("none", False), ("signed in", True), ("rejected", False), ("external", False)])
def test_an_overloaded_service_names_it_only_after_sign_in(trust, named):
    daemon, frames, peer = assemble_server(), [], Peer()
    daemon._enqueue = lambda websocket, kind, raw: frames.append(json.loads(raw))
    if trust != "none":
        daemon._client_authenticated_streams[peer] = SENDER
    if trust == "rejected":
        daemon._operator_rejected.add(peer)
    if trust == "external":
        daemon._client_dot_connections.add(peer)
    daemon._refuse_request(peer, {"type": "send", "request_id": "r"})
    assert frames == [{"type": "send.error", "request_id": "r", "error_code": "server_overloaded", "retryable": True,
                       **({"phase": "not_started"} if named else {})}]
