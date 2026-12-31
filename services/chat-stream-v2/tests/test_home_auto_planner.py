"""The service owns the new Chat opening, including recovery of a lost response."""
import json
import home_handover

import pytest

import home_discussion as discussion
from test_home_idea_chat import COMPOSITE_CHAT, SEAT_A, WORDS, home, planner

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
CONTEXT = "\n[Another thread also has this message. Answer only your part.]"


async def prepare(h, monkeypatch):
    ledger = h.composite.thread_ledger
    request = await discussion._write(ledger, lambda c: discussion.prepare_auto(c, COMPOSITE_CHAT, "m0", "Colors"))
    # Isolate the planner from the worker. No classification pass, desk acknowledgment or copy.
    monkeypatch.setattr(home_handover, "active", lambda *_: True)
    monkeypatch.setattr(home_handover, "context", lambda *_: CONTEXT)
    return request, lambda: discussion.open_auto(ledger, COMPOSITE_CHAT, "m0")


@pytest.mark.parametrize("lost", [False, True])
def test_new_place_opens_once_from_the_whole_source(tmp_path, monkeypatch, lost):
    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        request, drain = await prepare(h, monkeypatch)
        with pytest.raises(ValueError, match="home_discussion_not_pending"):
            await discussion.open_chat(h.composite, {"expected_revision": 1}, dispatch, SEAT_A, h.gen[SEAT_A])
        send = h.comms.send
        attempts = []

        async def observe(msg):
            attempts.append(msg["request_id"])
            assert await drain() is None
            assert msg["text"] == WORDS and msg["_auth_context"]["home_context"] == CONTEXT
            reply = await send(msg)
            if lost:
                raise ConnectionError("reply lost after paste")
            return reply

        monkeypatch.setattr(h.comms, "send", observe)
        if lost:
            with pytest.raises(ConnectionError):
                await drain()
            await h.move_to_b()
        result = await drain()
        assert result["thread_id"] and await drain() == result
        target = result["chat"]["stream_id"]
        assert attempts == [request] and pane.created == h.inputs_at(target) == 1
        receipt = await h.store.read_feature(lambda c: c.execute(
            "SELECT * FROM v2_send_receipts WHERE receipt_id=? ORDER BY rowid DESC", (result["receipt_id"],)).fetchone())
        assert receipt["display_text"] == WORDS
        assert json.loads(receipt["meta_json"])["voice"] == {"duration_s": 2.5}
        history = await h.store.fetch_session_event_tail(target, limit=10)
        assert [e["text"] for e in history if e["kind"] == "USER"] == [WORDS]

    home(tmp_path, monkeypatch, journey, enabled=False, media={"meta": {"voice": {"duration_s": 2.5}}})


def test_withdrawal_before_paste_never_injects(tmp_path, monkeypatch):
    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        _, drain = await prepare(h, monkeypatch)
        import home_handover
        send = h.comms.send

        async def withdraw(msg):
            monkeypatch.setattr(home_handover, "active", lambda *_: False)
            return await send(msg)

        monkeypatch.setattr(h.comms, "send", withdraw)
        with pytest.raises(ValueError, match="home_discussion_not_pending"):
            await drain()
        assert pane.created == 1 and not h.tmux.inputs

    home(tmp_path, monkeypatch, journey, enabled=False)


@pytest.mark.parametrize("revoke", [False, True])
def test_late_planner_proof_never_resends_or_exposes_without_authority(tmp_path, monkeypatch, revoke):
    import comms
    import test_thread_direct

    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        _, drain = await prepare(h, monkeypatch)

        async def delayed(*unused):
            pass

        with monkeypatch.context() as scope:
            scope.setattr(test_thread_direct, "native_event", delayed)
            scope.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", .05)
            assert await drain() is None
        assert await drain() is None
        target = await h.store.read_feature(lambda c: discussion._opening(c, COMPOSITE_CHAT, "m0")["target"])
        _, wire = h.tmux.inputs[-1]
        await test_thread_direct.native_event(h, target, wire, "user", "late-echo")
        if revoke:
            principal = await h.store.read_feature(lambda c: discussion.source(c, COMPOSITE_CHAT, "m0")[1])
            h.server.operator_credential_registry.revoke(principal.removeprefix("operator:"))
            with pytest.raises(ValueError, match="home_discussion_grant_revoked"):
                await drain()
            assert (await h.store.fetch_session(*target.split(":")))["visibility"] == "hidden"
        else:
            result = await drain()
            assert result["receipt_id"] and result["chat"]["stream_id"] == target
        assert pane.created == h.inputs_at(target) == 1

    home(tmp_path, monkeypatch, journey, enabled=False)


@pytest.mark.parametrize("field", ["source.digest", "home_decision.title", "planner"])
def test_changed_opening_is_still_refused(tmp_path, monkeypatch, field):
    async def journey(h, desk, dispatch, classify, publish):
        pane = planner(h, tmp_path, monkeypatch)
        request, drain = await prepare(h, monkeypatch)
        launch = discussion.thread_chat.launch

        async def changed(*args):
            session = await launch(*args)

            def alter(conn):
                with conn:
                    conn.execute("""UPDATE v2_home_discussions SET selection_json=json_set(selection_json, ?, 'different')
                                    WHERE send_key=?""", ("$." + field, request))
            await h.store.submit(alter)
            return session

        monkeypatch.setattr(discussion.thread_chat, "launch", changed)
        code = "home_decision_source_changed" if field == "source.digest" else "home_discussion_authority_changed"
        with pytest.raises(ValueError, match=code):
            await drain()
        assert pane.created == 1 and not h.tmux.inputs

    home(tmp_path, monkeypatch, journey, enabled=False)
