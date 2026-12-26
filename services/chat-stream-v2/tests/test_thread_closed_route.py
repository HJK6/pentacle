"""One operator decision, one durable thread receipt, even without a target ID."""
import asyncio

import pytest
import test_send_semantics
from store import Store
from test_advisor_rule_forward import operator
from test_assistant_composite_addressing import _run
from test_thread_direct import prepare
from test_thread_overlap import restart
from test_thread_record import enable, opened, rpc, show
from test_thread_start import BODY, KEY, clients, PENDING
from test_thread_wake import decide

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
APPEND = "thread_ledger.thread.append.v2"
STATUS = "thread_ledger.thread.append.status.v2"


@pytest.mark.parametrize("route", ["reopen", "new", "existing"])
@pytest.mark.parametrize("mobile_first", [False, True])
def test_closed_recovery(tmp_path, monkeypatch, route, mobile_first):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "closed.db")))

    async def journey(h):
        ledger, _ = await prepare(h)
        source, target = await opened(h), await opened(h, "Existing")
        await decide(h, source, "finish", "close", evidence="Done")
        async with clients(h, tmp_path) as devices:
            _, sender = devices[int(mobile_first)]
            _, reader = devices[int(not mobile_first)]
            async with operator(h, sender) as writer:
                async def selected():
                    return await writer.rpc("thread_ledger.thread.show", thread_id=source,
                                            include_context=True, append_protocol="composite_v2")
                await enable(h)
                current = await selected()
                assert current.get("closed_protocol") == "composite_v2", current
                decision = dict(route=route, expected_revision=current["revision"])
                if route == "existing":
                    decision["destination_id"] = target
                args = dict(thread_id=source, input=BODY, request_id=KEY)
                assert (await writer.rpc(APPEND, **args))["error_code"] == "thread_transition_invalid"
                stale = dict(decision, expected_revision="stale")
                assert (await writer.rpc(APPEND, **args, closed_decision=stale))["error_code"] == "thread_revision_conflict"
                args["closed_decision"] = decision
                committed = asyncio.Event()
                request = ledger.request

                async def observe(action, msg, auth):
                    response = await request(action, msg, auth)
                    if action == "thread.append.v2":
                        committed.set()
                    return response

                monkeypatch.setattr(ledger, "request", observe)
                await writer.send(dict(type=APPEND, **args))
                await asyncio.wait_for(committed.wait(), 3)
            ledger, _ = await restart(h, ledger)
            h.server.handlers.update(ledger.wire_handlers())
            await enable(h, "off")
            async with operator(h, reader) as peer:
                found = await peer.rpc(STATUS, request_id="find", original_request_id=KEY, thread_id=source)
                assert found.get("state") == "saved", found
                dest = found["destination_thread_id"]
                assert found["thread_id"] == source
                if route == "new":
                    assert dest not in (source, target)
                else:
                    assert dest == (source if route == "reopen" else target)
                assert (await show(h, source))["state"] == ("open" if route == "reopen" else "finished")
                if source != dest:
                    assert not (await peer.rpc(PENDING, thread_id=source))["pending"]
                item, = (await peer.rpc(PENDING, thread_id=dest))["pending"]
                assert item["request_id"] == KEY
                page = await peer.rpc("thread_ledger.timeline", thread=dest, full=True)
                assert [row["text"] for row in page["entries"] if row.get("request_id")] == [BODY]
                for blocked in {source, dest}:
                    ledger.public_append_standing_checker = lambda conn, identity: identity == blocked
                    denied = await peer.rpc(STATUS, thread_id=source, request_id="denied", original_request_id=KEY)
                    assert "destination_thread_id" not in denied and "dispatch_id" not in denied
                    if route == "new":
                        alternate = await peer.rpc("thread_ledger.thread.start.status.v2",
                                                   request_id="other", original_request_id=KEY)
                        assert "thread_id" not in alternate and "dispatch_id" not in alternate
                ledger.public_append_standing_checker = None
            async with operator(h, sender) as writer:
                replay = await writer.rpc(APPEND, **args)
                assert replay.get("destination_thread_id") == dest, replay
                for changed in [dict(args, input="Changed"), dict(args, closed_decision=dict(
                        route="new" if route != "new" else "reopen", expected_revision=current["revision"]))]:
                    assert "error_code" in await writer.rpc(APPEND, **changed)
                assert len((await writer.rpc("thread_ledger.thread.list"))["threads"]) == 2 + int(route == "new")

    _run(tmp_path, journey, front_desk=True)


def test_only_a_finished_thread_offers_the_closed_send_while_v2_writes_are_on(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        await enable(h, "off")
        source, active = await opened(h), await opened(h, "Active")
        await decide(h, source, "finish", "close", evidence="Done")

        async def offer(identity):
            return (await show(h, identity, append_protocol="composite_v2")).get("closed_protocol")

        assert await offer(source) is None
        await enable(h)
        assert await offer(source) == "composite_v2"
        assert await offer(active) is None
        await enable(h, "off")
        assert await offer(source) is None

    _run(tmp_path, journey, front_desk=True)


def test_competing_choices_and_audience_change(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, _ = await prepare(h)
        await enable(h)
        source, target = await opened(h), await opened(h, "Existing")
        revision = (await decide(h, source, "finish", "done", evidence="Complete"))["revision"]
        async with clients(h, tmp_path) as ((_, desktop), (_, phone)):
            async with operator(h, desktop) as a, operator(h, phone) as b, operator(h, desktop) as c:
                def send(client, route):
                    decision = dict(route=route, expected_revision=revision)
                    if route == "existing":
                        decision.update(destination_id=target)
                    return client.rpc(APPEND, thread_id=source, request_id=KEY, input=BODY, closed_decision=decision)

                def status():
                    return b.rpc(STATUS, thread_id=source, request_id="find", original_request_id=KEY)

                ledger.public_append_standing_checker = lambda conn, identity: identity == target
                assert "error_code" in await send(a, "existing")
                assert (await status())["state"] == "unknown"
                ledger.public_append_standing_checker = None
                saved = await asyncio.gather(send(a, "existing"), send(b, "reopen"), send(c, "new"))
                winner, = [reply for reply in saved if reply.get("state") == "saved"]
                assert sum("error_code" in reply for reply in saved) == 2
                assert await h.receipts() == (1, 1)
                dest = winner["destination_thread_id"]
                assert (await status())["destination_thread_id"] == dest
                for blocked in (source, dest):
                    ledger.public_append_standing_checker = lambda conn, identity: identity == blocked
                    hidden = await status()
                    assert "destination_thread_id" not in hidden and "dispatch_id" not in hidden
                ledger.public_append_standing_checker = None
                assert (await status())["destination_thread_id"] == dest
                assert (await show(h, source))["state"] == ("open" if source == dest else "finished")
                assert len((await a.rpc("thread_ledger.thread.list"))["threads"]) == 2 + int(dest not in (source, target))

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("route", ["reopen", "new", "existing"])
def test_admission_interruption_rolls_back_lifecycle(tmp_path, monkeypatch, route):
    import thread_record

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        await enable(h)
        source, target = await opened(h), await opened(h, "Existing")
        revision = (await decide(h, source, "finish", "done", evidence="Complete"))["revision"]
        decision = dict(route=route, expected_revision=revision)
        if route == "existing":
            decision.update(destination_id=target)
        async with clients(h, tmp_path) as ((_, sender), _):
            async with operator(h, sender) as writer:
                args = dict(thread_id=source, input=BODY, request_id=KEY, closed_decision=decision)
                def interrupt(*args):
                    raise ValueError("fixture_interruption")
                with monkeypatch.context() as patch:
                    patch.setattr(thread_record.Destination, "link", interrupt)
                    failed = await writer.rpc(APPEND, **args)
                    assert failed.get("error_code") == "fixture_interruption", failed
                assert (await show(h, source))["revision"] == revision
                assert await h.receipts() == (0, 0)
                assert len((await writer.rpc("thread_ledger.thread.list"))["threads"]) == 2
                missing = await writer.rpc(STATUS, thread_id=source, original_request_id=KEY, request_id="find")
                assert missing["state"] == "unknown" and "destination_thread_id" not in missing
                assert (await writer.rpc(APPEND, **args))["state"] == "saved"

    _run(tmp_path, journey, front_desk=True)


def test_message_reopens_finished_thread_with_evolution_retired(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        source = await opened(h)
        await rpc(h, "thread.finish", thread_id=source)
        async with clients(h, tmp_path) as ((_, desktop), _):
            async with operator(h, desktop) as writer:
                async def selected():
                    return await writer.rpc("thread_ledger.thread.show", thread_id=source,
                                            include_context=True, append_protocol="composite_v2")
                await enable(h)
                current = await selected()
                assert current.get("closed_protocol") == "composite_v2", current
                decision = dict(route="reopen", expected_revision=current["revision"])
                saved = await writer.rpc(APPEND, thread_id=source, input=BODY, request_id=KEY, closed_decision=decision)
                assert saved.get("destination_thread_id") == source, saved
                reopened = await selected()
                assert reopened["state"] == "open" and "closed_protocol" not in reopened, reopened
                page = await writer.rpc("thread_ledger.timeline", thread=source, full=True)
                assert [row["text"] for row in page["entries"] if row.get("request_id") == KEY] == [BODY]
                # The same request replays its receipt. A new one with the old decision is refused.
                replay = await writer.rpc(APPEND, thread_id=source, input=BODY, request_id=KEY, closed_decision=decision)
                assert replay.get("dispatch_id") == saved["dispatch_id"], replay
                late = await writer.rpc(APPEND, thread_id=source, input=BODY, request_id="late", closed_decision=decision)
                assert late["error_code"] == "thread_revision_conflict", late
                assert (await rpc(h, "setting.get", name="thread.evolution.writes"))["retired"] is True

    _run(tmp_path, journey, front_desk=True)
