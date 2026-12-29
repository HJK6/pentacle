"""Thread ownership through the actual question, report and assignment handlers."""
from contextlib import asynccontextmanager
import json

import pytest

from assets import Assets
from notify import Notify
from outbound_notices import OutboundNoticeQueue
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_question_contract_d3 import _ask
from test_report_cards_real_assets import _body
from test_thread_direct import close_lead, install_transcript, prepare
from test_thread_record import opened as desk_opened
from test_thread_registry import OPERATOR, command, opened
from test_thread_post_wire import grant
import thread_tags as tags


pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def enable(h, value, caller=OPERATOR):
    return await h.ledger.request("setting.set", {"name": tags.ASSET_WRITES, "value": value}, caller)


@asynccontextmanager
async def setup(h, tmp_path, monkeypatch, *, enabled=True):
    await prepare(h)
    install_transcript(h, monkeypatch)
    h.ledger.questions_path = str(tmp_path / "notifications.db")
    if enabled:
        await enable(h, "on")
    async with services(h, tmp_path) as (notify, assets):
        # Review needs a proven public opening for the thread that owns the card.
        identity = await desk_opened(h, "Publication")
        await command(h, "lead.set", identity, stream=SENDER)
        yield identity, notify, assets


@asynccontextmanager
async def services(h, tmp_path):
    h.queue = OutboundNoticeQueue(h.store, h.comms)
    notify = Notify(h.ledger.questions_path, comms=h.comms, sessions=h.sessions,
                    notice_store=h.store, outbound=h.queue)
    notify.thread_ledger = h.ledger
    previous = getattr(h.server, "notify", None)
    h.server.notify = notify
    await notify.start()
    assets = Assets(str(tmp_path / "assets.db"), sessions=h.sessions)
    try:
        await assets.start()
        assets.notify = notify
        notify.report_assets = assets
        yield notify, assets
    finally:
        h.server.notify = previous
        await assets.stop()
        await notify.stop()


def ask(h, identity, qid="q-public"):
    return {**_ask(qid, producer=SENDER), "_auth_context": h.peer(), "thread_id": identity}


def publish(h, identity):
    return {"type": "asset.publish", "stream_id": SENDER, "asset_id": "findings",
            "title": "Findings", "content_type": "report", "body": _body(),
            "thread_id": identity, "_auth_context": h.peer()}


async def status(notify):
    return (await notify.prompt({"type": "prompt.status", "question_id": "q-public",
                                 "_auth_context": OPERATOR}))["question"]


async def get(assets):
    return (await assets.asset({"type": "asset.get", "stream_id": SENDER,
                                "asset_id": "findings", "_auth_context": OPERATOR}))["asset"]


def test_replacement_preserves_question_and_report(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            asked = await notify.prompt(ask(h, identity))
            assert asked["type"] == "prompt.ask.ok", asked
            published = await assets.asset(publish(h, identity))
            assert published["type"] == "asset.publish.ok", published
            replacement = await command(h, "lead.set", identity, stream=SEAT_B)
            question, report = await status(notify), await get(assets)
            assert question["state"] == "open"
            assert question["notification_id"] == asked["question"]["notification_id"]
            assert report["revision"] == published["asset"]["revision"] == 1
            for item in (question, report):
                assert item["origin_thread_id"] == identity
                assert item["author"] == {"stream_id": SENDER, "generation": h.gen[SENDER]}
                assert item["handler"] == replacement["lead"]
    _run(tmp_path, body, front_desk=True)


def test_handoff_inventory_does_not_mistake_thread_author_for_owner(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, _):
            asked = await notify.prompt(ask(h, identity))
            assert asked["type"] == "prompt.ask.ok", asked
            source, target = (await h.store.fetch_session(*SENDER.split(":", 1)),
                              await h.store.fetch_session(*SEAT_B.split(":", 1)))
            assert await notify.transfer_questions_for_handoff(source, target) == 0
            await h.store.work_lane_handoff(SENDER, SEAT_B)
            question = await status(notify)
            assert question["author"]["stream_id"] == SENDER
            assert question["handler"] == {"stream_id": SEAT_B, "generation": h.gen[SEAT_B]}
            # A stop at watch custody must not report the author as still responsible.
            refs = await notify.handoff_references(SENDER, h.gen[SENDER])
            assert "q-public" not in refs["questions"]
            assert question["notification_id"] not in await notify.questions_owned_by(SENDER, h.gen[SENDER])
            await answer(notify)
            assert await h.queue.drain_once(force=True) == 1
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 0
            assert h.inputs_at(SEAT_B) == 1 and not h.inputs_at(SENDER)
    _run(tmp_path, body, front_desk=True)


def test_departure_does_not_expire_thread_question(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, _):
            asked = await notify.prompt(ask(h, identity))
            assert asked["type"] == "prompt.ask.ok", asked
            assert not await notify._db.call("transfer_open_questions_for_handoff",
                                             SENDER, h.gen[SENDER], SEAT_B, h.gen[SEAT_B])
            parts = [{"source": SENDER, "source_generation": h.gen[SENDER],
                      "target": SEAT_B, "target_generation": h.gen[SEAT_B]}]
            assert await notify._db.call("host_transfer_questions", parts) == {
                (SENDER, h.gen[SENDER], "q-public"): False}
            assert await notify._db.call("project_host_transfers", parts) == 0
            await notify.expire_questions_for_closed_producer(SENDER, generation=h.gen[SENDER])
            still_open = await status(notify)
            assert still_open["state"] == "open" and still_open["producer_stream_id"] == SENDER
    _run(tmp_path, body, front_desk=True)


async def answer(notify):
    result = await notify.prompt({"type": "prompt.answer", "question_id": "q-public",
                                  "selections": ["yes"], "_auth_context": OPERATOR})
    assert result["type"] == "prompt.answer.ok", result
    return result["question"]


@pytest.mark.parametrize("change", ["before_answer", "after_enqueue", "unassigned"])
def test_saved_answer_follows_assignment_once(tmp_path, monkeypatch, change):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, _):
            asked = await notify.prompt(ask(h, identity))
            nid = asked["question"]["notification_id"]
            if change == "before_answer":
                await command(h, "lead.set", identity, stream=SEAT_B)
            if change == "unassigned":
                await command(h, "lead.clear", identity)
            saved = await answer(notify)
            assert saved["answer"]["selections"] == ["yes"]
            if change == "after_enqueue":
                await command(h, "lead.set", identity, stream=SEAT_B)
            if change != "before_answer":
                assert await h.queue.drain_once(force=True) == 0
                assert not h.tmux.inputs
                record = await notify._db.call("get_notification", nid)
                assert record["resolution"]["delivery_status"] == "pending"
                if change == "unassigned":
                    await command(h, "lead.set", identity, stream=SEAT_B)
                await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 1
            assert h.inputs_at(SEAT_B) == 1 and not h.inputs_at(SENDER)
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 0
            current = await status(notify)
            assert current["state"] == "consumed" and current["answer"] == saved["answer"]
            assert current["producer_stream_id"] == SENDER
            assert len(h.tmux.inputs) == 1
    _run(tmp_path, body, front_desk=True)


def test_default_off_operator_only_no_implicit_fallback(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch, enabled=False) as (identity, notify, assets):
            desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await enable(h, "on", desk)
            assert (await notify.prompt(ask(h, identity)))["type"] == "prompt.error"
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.error"
            assert await notify._db.call("get_agent_question", "q-public") is None
            assert await assets.report_row(SENDER, "findings") is None
            ordinary = publish(h, identity)
            del ordinary["thread_id"]
            report = (await assets.asset(ordinary))["asset"]
            assert "origin_thread_id" not in report and "author_generation" not in report
            await enable(h, "on")
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.error"
            assert await assets.report_row(SENDER, "findings") == report
    _run(tmp_path, body, front_desk=True)


def test_legacy_question_from_same_producer_still_blocks_release(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, _):
            assert (await notify.prompt(ask(h, identity)))["ok"]
            ordinary = ask(h, identity, "q-legacy")
            del ordinary["thread_id"]
            legacy = (await notify.prompt(ordinary))["question"]
            assert "origin_thread_id" not in legacy
            for action in ("lead.set", "lead.clear"):
                with pytest.raises(ValueError, match="thread_question_pending"):
                    await command(h, action, identity, stream=SEAT_B)
            assert (await command(h, "show", identity))["lead"]["stream_id"] == SENDER
            assert await notify.expire_questions_for_closed_producer(
                SENDER, generation=h.gen[SENDER]) == [legacy["notification_id"]]
            await command(h, "lead.set", identity, stream=SEAT_B)
            assert (await status(notify))["state"] == "open"
    _run(tmp_path, body, front_desk=True)


def test_rollback_restart_and_reused_seat_without_assignment(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            asked = (await notify.prompt(ask(h, identity)))["question"]
            published = (await assets.asset(publish(h, identity)))["asset"]
            await enable(h, "off")
            await close_lead(h, {"stream_id": SENDER, "generation": h.gen[SENDER]})
        async with services(h, tmp_path) as (notify, assets):
            question, report = await status(notify), await get(assets)
            assert question["notification_id"] == asked["notification_id"]
            assert report["revision"] == published["revision"]
            assert question["state"] == "open" and question["handler"] is report["handler"] is None
            row = await h.sessions.open(*SENDER.split(":"), provider="claude", pane_status="pane_alive")
            assert row["session_generation"] != h.gen[SENDER]
            assert (await status(notify))["handler"] is None
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.error"
            assert (await notify.prompt(ask(h, identity, "q-stale")))["type"] == "prompt.error"
            replacement = await command(h, "lead.set", identity, stream=SEAT_B)
            assert (await status(notify))["handler"] == (await get(assets))["handler"] == replacement["lead"]
            await answer(notify)
            assert await h.queue.drain_once(force=True) == 1
            assert h.inputs_at(SEAT_B) == 1 and not h.inputs_at(SENDER)
    _run(tmp_path, body, front_desk=True)


def test_replay_cannot_rebind_or_reanchor_an_existing_item(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            other = await opened(h, "Other")
            report = dict(publish(h, identity), spec_id="spec_shared")
            asked = await notify.prompt(ask(h, identity))
            assert (await notify.prompt(ask(h, identity)))["question"] == asked["question"]
            original = (await assets.asset(report))["asset"]
            await command(h, "lead.clear", identity)
            await command(h, "lead.set", other, stream=SENDER)
            retry = await notify.prompt(ask(h, other))
            assert retry["error_code"] == "prompt_question_replay_conflict"
            assert (await assets.asset(dict(report, thread_id=other)))["type"] == "asset.error"
            del report["thread_id"]
            assert (await assets.asset(report))["type"] == "asset.error"
            await command(h, "lead.set", identity, stream=SEAT_B)
            successor = h.peer(stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
            alias = dict(report, thread_id=identity, stream_id=SEAT_B, _auth_context=successor)
            assert (await assets.asset(alias))["type"] == "asset.error"
            assert await assets.report_row(SENDER, "findings") == original
            assert (await status(notify))["origin_thread_id"] == identity
            # Neither the current lead nor a client-supplied spec grants row access.
            denied = await assets.asset(dict(report, type="asset.get", _auth_context=successor))
            assert denied["error_code"] == "asset_unauthorized"
            listing = {"type": "asset.list", "spec_id": "spec_shared"}
            assert not (await assets.asset(dict(listing, _auth_context=successor)))["assets"]
            assert (await assets.asset(dict(listing, _auth_context=OPERATOR)))["assets"][0]["asset_id"] == "findings"
    _run(tmp_path, body, front_desk=True)


def test_wire_uses_verified_publisher_and_generation(tmp_path, monkeypatch):
    class Peer:
        remote_address = ("127.0.0.1", 12345)

    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            h.server.handlers.update(assets.wire_handlers())
            h.server.handlers.update(notify.wire_handlers())
            token = await grant(h, (SENDER, h.gen[SENDER]))
            other = await grant(h, (SEAT_B, h.gen[SEAT_B]))

            async def dispatch(msg, key):
                frame = dict(msg, stream_token=key, from_stream_id=SENDER)
                return (await h.server._dispatch(json.dumps(frame), websocket=Peer()))[0]

            for frame in (ask(h, identity), publish(h, identity)):
                assert (await dispatch(frame, other))["type"].endswith(".error")
            assert (await dispatch(dict(publish(h, identity), producer=SEAT_B), token))["type"] == "asset.error"
            assert (await dispatch(dict(publish(h, identity), stream_id=SEAT_B), token))["type"] == "asset.error"
            assert (await dispatch(ask(h, identity), token))["type"] == "prompt.ask.ok"
            assert (await dispatch(publish(h, identity), token))["type"] == "asset.publish.ok"
            assert (await get(assets))["author"] == (await status(notify))["author"]
    _run(tmp_path, body, front_desk=True)


def test_revoked_audience_blocks_reads_and_delivery(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await notify.prompt(ask(h, identity))
            await assets.asset(publish(h, identity))
            await answer(notify)

            def restrict(conn):
                with conn:
                    conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                                 (identity, "restricted", "operator:other", "fixture", "{}"))

            await h.store.submit(restrict)
            denied = await notify.prompt({"type": "prompt.status", "question_id": "q-public",
                                          "_auth_context": OPERATOR})
            assert denied["error_code"] == "question_unauthorized"
            denied = await assets.asset(dict(publish(h, identity), type="asset.get", _auth_context=OPERATOR))
            assert denied["error_code"] == "asset_unauthorized"
            listing = await assets.asset({"type": "asset.list", "stream_id": SENDER, "_auth_context": OPERATOR})
            assert listing["assets"] == []
            assert await h.queue.drain_once(force=True) == 0 and not h.tmux.inputs
            assert (await notify.prompt(ask(h, identity, "q-other")))["type"] == "prompt.error"
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.error"
    _run(tmp_path, body, front_desk=True)


def test_departed_author_cannot_mutate_or_read_as_current_lead(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            assert (await notify.prompt(ask(h, identity)))["ok"]
            original = (await assets.asset(publish(h, identity)))["asset"]
            await command(h, "lead.set", identity, stream=SEAT_B)
            for action in ("prompt.cancel", "prompt.status"):
                reply = await notify.prompt({"type": action, "question_id": "q-public", "_auth_context": h.peer()})
                assert reply["error_code"] == "question_unauthorized"
            forbidden = await assets.asset(dict(publish(h, identity), type="asset.delete"))
            assert forbidden["type"] == "asset.error"
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.error"
            assert await assets.report_row(SENDER, "findings") == original
            assert (await status(notify))["state"] == "open"
    _run(tmp_path, body, front_desk=True)


def test_prior_attempt_is_never_redirected(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, _):
            await notify.prompt(ask(h, identity))
            saved = await answer(notify)
            notice_id, = await h.store.list_outbound_notice_ids(force=True)
            assert await h.store.claim_outbound_notice(notice_id, owner="fixture", lease_s=30)
            await h.store.fail_outbound_notice(notice_id, owner="fixture", error="uncertain",
                                               next_action="inspect", next_attempt_at=0)
            await command(h, "lead.set", identity, stream=SEAT_B)
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 0
            row = await h.store.read_feature(lambda conn: dict(conn.execute(
                "SELECT * FROM v2_outbound_notices WHERE notice_id=?", (notice_id,)).fetchone()))
            assert row["recipient_stream_id"] == SENDER and row["attempts"] == 1
            assert row["terminal_at"] is None and not h.tmux.inputs
            assert (await status(notify))["answer"] == saved["answer"]
    _run(tmp_path, body, front_desk=True)


def test_bound_report_card_must_share_origin_and_current_revision(tmp_path, monkeypatch):
    from test_report_cards_real_assets import _card
    from test_typed_question_cards import _ask as card_ask

    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await assets.asset(publish(h, identity))
            question = card_ask(_card(SENDER, 1, asset_id="findings"), "review",
                                producer=SENDER, generation=h.gen[SENDER])
            assert (await notify.prompt(question))["type"] == "prompt.error"
            assert (await notify.prompt(dict(question, thread_id=identity)))["type"] == "prompt.ask.ok"
            second = await assets.asset(dict(publish(h, identity), body=_body("revision two")))
            assert second["asset"]["revision"] == 2
            assert (await notify._db.call("get_agent_question", "review"))["state"] != "open"
            await command(h, "lead.clear", identity)
            other = await opened(h, "Unrelated")
            await command(h, "lead.set", other, stream=SENDER)
            changed = card_ask(_card(SENDER, 2, asset_id="findings"), "another",
                               producer=SENDER, generation=h.gen[SENDER])
            assert (await notify.prompt(dict(changed, thread_id=other)))["type"] == "prompt.error"
    _run(tmp_path, body, front_desk=True)


def test_existing_merge_link_changes_only_the_handler(tmp_path, monkeypatch):
    from test_thread_lifecycle import decision

    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (origin, notify, assets):
            await notify.prompt(ask(h, origin))
            await assets.asset(publish(h, origin))
            target = await opened(h, "Destination")
            assigned = await command(h, "lead.set", target, stream=SEAT_B)
            await decision(h, "merge", origin, "combine", survivor_id=target,
                           expected_survivor_revision=assigned["revision"])
            for item in (await get(assets), await status(notify)):
                assert item["origin_thread_id"] == origin
                assert item["handler"] == assigned["lead"]
            preview = await command(h, "merge.undo.preview", origin, survivor_id=target)
            await decision(h, "merge.undo", origin, "undo", survivor_id=target, work_tags=preview["work_tags"],
                           expected_survivor_revision=(await command(h, "show", target))["revision"])
            for item in (await get(assets), await status(notify)):
                assert item["origin_thread_id"] == origin and item["handler"] is None
    _run(tmp_path, body, front_desk=True)


def test_same_stream_reopened_does_not_inherit_queued_answer(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, assets):
            await notify.prompt(ask(h, identity))
            await assets.asset(publish(h, identity))
            await answer(notify)
            await close_lead(h, {"stream_id": SENDER, "generation": h.gen[SENDER]})
            row = await h.sessions.open(*SENDER.split(":"), provider="claude", pane_status="pane_alive")
            assert await h.queue.drain_once(force=True) == 0 and not h.tmux.inputs
            replacement = await command(h, "lead.set", identity, stream=SENDER)
            assert replacement["lead"]["generation"] == row["session_generation"] != h.gen[SENDER]
            assert (await assets.asset(publish(h, identity)))["type"] == "asset.error"
            newer = h.peer(session_generation=row["session_generation"])
            assert (await assets.asset(dict(publish(h, identity), _auth_context=newer)))["type"] == "asset.error"
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 1
            for item in (await get(assets), await status(notify)):
                assert item["author"]["generation"] == h.gen[SENDER]
                assert item["handler"] == replacement["lead"]
    _run(tmp_path, body, front_desk=True)


def test_recovery_wins_enqueue_during_reassignment(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, _):
            await notify.prompt(ask(h, identity))
            enqueue = h.queue.enqueue

            async def interleave(**kwargs):
                monkeypatch.setattr(h.queue, "enqueue", enqueue)
                await command(h, "lead.set", identity, stream=SEAT_B)
                await notify.recover_once()
                return await enqueue(**kwargs)

            monkeypatch.setattr(h.queue, "enqueue", interleave)
            await answer(notify)
            assert await h.queue.drain_once(force=True) == 1
            assert h.inputs_at(SEAT_B) == 1 and not h.inputs_at(SENDER)
            assert (await status(notify))["state"] == "consumed"
    _run(tmp_path, body, front_desk=True)


async def protected_home(h, tmp_path, monkeypatch):
    from test_assistant_home_protection import _landed, clients, operator, input_row, COMPOSITE_CHAT
    from test_thread_cutover import cutoff
    from test_thread_record import enable as enable_append, rpc
    h.composite.thread_ledger = h.ledger
    await enable_append(h)
    await cutoff(h)
    await rpc(h, "setting.set", name=tags.PROTECTED_HOME, value="on")
    h.composite.dispatch = _landed
    monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
    async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as web:
        saved = await web.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="opening",
                               message="Example request", thread_home_v2=True)
        assert saved.get("receipt_id")
    return json.loads((await input_row(h, "opening"))["route_json"])["home_thread_id"]


def test_desk_one_offs_survive_retries_and_restart_without_a_handler(tmp_path, monkeypatch):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (_, notify, assets):
            home = await protected_home(h, tmp_path, monkeypatch)
            desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
            question = dict(_ask("q-public", producer=SEAT_A), thread_id=home, _auth_context=desk)
            report = dict(publish(h, home), stream_id=SEAT_A, _auth_context=desk)
            assert (await notify.prompt(ask(h, "new", "spoof")))["type"] == "prompt.error"
            assert (await assets.asset(publish(h, "new")))["type"] == "asset.error"
            assert (await assets.asset(dict(report, asset_id=None)))["type"] == "asset.error"
            assert len((await h.ledger.request("thread.list", {}, OPERATOR))["threads"]) == 1
            asked = await notify.prompt(question)
            assert asked["type"] == "prompt.ask.ok", asked
            saved = asked["question"]
            assert (await notify.prompt(question))["question"]["notification_id"] == saved["notification_id"]
            published = await assets.asset(report)
            assert published["type"] == "asset.publish.ok", published
            original = published["asset"]
            assert original["origin_thread_id"] == saved["origin_thread_id"] == home
            assert (await assets.asset(report))["asset"]["revision"] == 1
            await close_lead(h, {"stream_id": SEAT_A, "generation": h.gen[SEAT_A]})
        async with services(h, tmp_path) as (notify, assets):
            pending = await status(notify)
            stored = (await assets.asset(dict(report, type="asset.get", _auth_context=OPERATOR)))["asset"]
            assert pending["state"] == "open" and pending["notification_id"] == saved["notification_id"]
            assert pending["handler"] is stored["handler"] is None
            assert stored["revision"] == 1 and stored["current_thread_id"] == original["origin_thread_id"]
            assert pending["current_thread_id"] == saved["origin_thread_id"]
            await answer(notify)
            assert await h.queue.drain_once(force=True) == 0
            await h.move_to_b()
            await notify.recover_once()
            assert await h.queue.drain_once(force=True) == 1
            assert h.inputs_at(SEAT_B) == 1 and not h.inputs_at(SEAT_A)
    _run(tmp_path, body, front_desk=True)


def test_one_off_report_review_uses_the_report_thread_and_rejects_mismatches(tmp_path, monkeypatch):
    from test_report_cards_real_assets import _card
    from test_typed_question_cards import _ask as card_ask

    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (other, notify, assets):
            home = await protected_home(h, tmp_path, monkeypatch)
            desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
            report = dict(publish(h, home), stream_id=SEAT_A, _auth_context=desk)
            identity = (await assets.asset(report))["asset"]["origin_thread_id"]
            question = card_ask(_card(SEAT_A, 1, asset_id="findings"), "review",
                                producer=SEAT_A, generation=h.gen[SEAT_A])
            for invalid in ("new", other):
                assert (await notify.prompt(dict(question, thread_id=invalid)))["type"] == "prompt.error"
            asked = await notify.prompt(dict(question, thread_id=identity))
            assert asked["type"] == "prompt.ask.ok", asked
            assert asked["question"]["origin_thread_id"] == identity
            assert (await assets.asset(dict(report, body=_body("changed"))))["type"] == "asset.publish.ok"
            assert (await assets.report_row(SEAT_A, "findings"))["revision"] == 2
            assert len((await h.ledger.request("thread.list", {}, OPERATOR))["threads"]) == 1
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("with_picture", [False, True])
def test_interrupted_desk_question_reuses_its_opening(tmp_path, monkeypatch, with_picture):
    from test_typed_question_cards import _ask as card_ask, _cases, _seeded

    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (_, notify, assets):
            home = await protected_home(h, tmp_path, monkeypatch)
            desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
            question = dict(_ask("q-public", producer=SEAT_A), thread_id=home, _auth_context=desk)

            if with_picture:
                question = dict(card_ask(_seeded(_cases()["decision-pictures"]), "q-public",
                                         producer=SEAT_A, generation=h.gen[SEAT_A]), thread_id=home)

            async def interrupt(*args, **kwargs):
                raise ValueError("interrupted")

            with monkeypatch.context() as patch:
                patch.setattr(notify, "_prompt_publish", interrupt)
                failed = await notify.prompt(question)
                assert failed["message"] == "interrupted"
            rows = (await h.ledger.request("thread.list", {}, OPERATOR))["threads"]
            assert len(rows) == 1
            assert await notify._db.call("get_agent_question", "q-public") is None
        async with services(h, tmp_path) as (notify, _):
            await enable(h, "off")
            retry = await notify.prompt(question)
            if with_picture:
                assert retry["type"] == "prompt.error"
                assert retry["message"] == "thread_assets_disabled"
                assert await notify._db.call("get_agent_question", "q-public") is None
            else:
                assert retry["type"] == "prompt.ask.ok", retry
                assert retry["question"]["origin_thread_id"] == home
            await enable(h, "on")
            saved = (await notify.prompt(question))["question"]
            if not with_picture:
                assert saved["notification_id"] == retry["question"]["notification_id"]
            assert saved["origin_thread_id"] == home
            assert len((await h.ledger.request("thread.list", {}, OPERATOR))["threads"]) == 1
    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("target", ["desk", "explicit_home", "lead"])
def test_cutover_plain_questions_without_report_assets(tmp_path, monkeypatch, target):
    async def body(h):
        async with setup(h, tmp_path, monkeypatch, enabled=False) as (thread, notify, assets):
            home = await protected_home(h, tmp_path, monkeypatch)
            if target == "lead":
                question = ask(h, thread)
                origin = thread
            else:
                desk = h.peer(stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
                question = dict(_ask("q-public", producer=SEAT_A), _auth_context=desk)
                origin = home
                if target == "explicit_home":
                    question["thread_id"] = home
                    question["envelope"]["card"] = {"v": 1, "kind": "decision"}
            result = await notify.prompt(question)
            assert result["type"] == "prompt.ask.ok", result
            saved = result["question"]
            assert saved["origin_thread_id"] == origin
            retry = await notify.prompt(question)
            assert retry["question"]["notification_id"] == saved["notification_id"]
            assert (await answer(notify))["answer"]["selections"] == ["yes"]
            assert (await assets.asset(publish(h, thread)))["type"] == "asset.error"
            assert await assets.report_row(SENDER, "findings") is None
    _run(tmp_path, body, front_desk=True)


def test_cutover_question_boundaries_without_report_assets(tmp_path, monkeypatch):
    from test_report_cards_real_assets import _card
    from test_typed_question_cards import _ask as card_ask

    async def body(h):
        async with setup(h, tmp_path, monkeypatch, enabled=False) as (thread, notify, _):
            home = await protected_home(h, tmp_path, monkeypatch)
            unbound = ask(h, thread)
            del unbound["thread_id"]
            denied = await notify.prompt(unbound)
            assert denied["error_code"] == "thread_writer_upgrade_required"
            assert "--thread-id" in denied.get("message", "") and "desk" in denied["message"]
            report = card_ask(_card(SENDER, 1, asset_id="findings"), "review",
                              producer=SENDER, generation=h.gen[SENDER])
            assert (await notify.prompt(dict(report, thread_id=thread)))["message"] == "thread_assets_disabled"
            assert (await notify.prompt(ask(h, home)))["type"] == "prompt.error"
            other = await opened(h, "Other")
            assert (await notify.prompt(ask(h, other)))["type"] == "prompt.error"
            assert await notify._db.call("get_agent_question", "q-public") is None
    _run(tmp_path, body, front_desk=True)


def test_answer_filing_after_lead_change_preserves_finish_revision(tmp_path, monkeypatch):
    from test_thread_record import rpc, show
    from thread_filing import ThreadLedgerFiling

    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, _):
            filing = ThreadLedgerFiling(h.ledger)
            assert (await notify.prompt(ask(h, identity)))["type"] == "prompt.ask.ok"
            await filing.tick()
            await command(h, "lead.set", identity, stream=SEAT_B)
            before = (await show(h, identity))["revision"]
            await answer(notify)
            await h.queue.drain_once(force=True)
            assert (await status(notify))["state"] == "consumed"
            revision = (await show(h, identity))["revision"]
            assert revision != before
            await filing.tick()
            result = await rpc(h, "thread.finish", thread_id=identity, request_id="complete",
                               expected_revision=revision, reason="Answered", evidence="Delivered")
            assert result["state"] == "finished"

    _run(tmp_path, body, front_desk=True)


def test_unfiled_question_revision_follows_origin_when_lead_moves(tmp_path, monkeypatch):
    from test_thread_record import show
    from thread_filing import ThreadLedgerFiling

    async def body(h):
        async with setup(h, tmp_path, monkeypatch) as (identity, notify, _):
            assert (await notify.prompt(ask(h, identity)))["type"] == "prompt.ask.ok"
            await command(h, "lead.clear", identity)
            other = await opened(h, "Another thread")
            await command(h, "lead.set", other, stream=SENDER)
            before = (await show(h, identity))["revision"]
            assert (await notify.prompt(ask(h, other, "q-other")))["type"] == "prompt.ask.ok"
            assert (await show(h, identity))["revision"] == before
            await answer(notify)
            answered = (await show(h, identity))["revision"]
            assert answered != before
            await ThreadLedgerFiling(h.ledger).tick()
            assert (await show(h, identity))["revision"] == answered

    _run(tmp_path, body, front_desk=True)
