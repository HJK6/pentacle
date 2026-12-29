"""Default activation, audited desk recovery and reminders while review is off."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json

import pytest

from _shared.notifications_store import NotificationStore
from outbound_notices import OutboundNoticeQueue
from sessions import VerbError
import thread_review_events as events
import thread_tags as tags
from thread_filing import ThreadLedgerFiling
from test_thread_finish_notice import prepared
from test_thread_lead_moves import auth
from test_thread_post_wire import daemon
from test_thread_registry import command
from test_thread_review import reviewed, rotate, switch
from test_thread_rolling import enable, live, read_job, review_notices, send, state, suggest, tap

pytestmark = pytest.mark.asyncio
ISSUE = "Repair a stuck delivery"


async def change(h, value, name=tags.ROLLING, *, reason=ISSUE, caller=None, **fields):
    return await h.ledger.request("setting.set", dict(name=name, value=value, reason=reason, **fields),
                                  caller or h.desk)


async def audit(h, name=tags.ROLLING):
    return await h.store.read_feature(lambda c: [dict(row) for row in c.execute(
        "SELECT * FROM v2_thread_status_setting_audit WHERE setting=? ORDER BY audit_id", (name,))])


async def restart(h):
    await h.ledger.initialize()
    assert h.ledger.available and h.ledger.init_error is None


async def preview(h):
    return await command(h, "due", caller=h.desk, preview=True)


@pytest.mark.parametrize("case", ["fresh", "upgrade", "store-late"])
async def test_unset_starts_when_ready_once(tmp_path, case):
    async with daemon(tmp_path) as h:
        h.desk, h.phones = await prepared(h)
        assert not (await preview(h))["enabled"] and not await audit(h)
        path = str(tmp_path / "questions.db")
        with closing(NotificationStore(path)):
            h.ledger.questions_path = path if case != "store-late" else None
            if case == "upgrade":
                await h.store.put(tags.CLOSE_CHECK, "on")
            await restart(h)
            if case == "store-late":
                assert not await audit(h)
                h.ledger.questions_path = path
                await events.drain(h.ledger)
            if case != "upgrade":
                assert await h.store.get(tags.CLOSE_CHECK) is None
            assert (await preview(h))["enabled"], "unset rolling review did not start"
            assert await h.store.get(tags.ROLLING) == "on"
            row, = await audit(h)
            assert (row["old_value"], row["new_value"]) == ("off", "on")
            assert row["reason"] and row["actor"] and row["ruling_message_id"] is None
            job = await read_job(h)
            assert job["version"] == 1
            await restart(h)
            assert await read_job(h) == job and await audit(h) == [row]
            assert (await preview(h))["enabled"] and not h.phones.sent


@pytest.mark.parametrize("caller", ["desk", "operator"])
async def test_explicit_off_before_ready_survives_upgrade(tmp_path, caller):
    async with daemon(tmp_path) as h:
        h.desk, _ = await prepared(h)
        if caller == "desk":
            await change(h, "off")
        else:
            await switch(h, tags.ROLLING, "off")
        assert await h.store.get(tags.ROLLING) == "off", "explicit off must be stored"
        before = await audit(h)
        assert len(before) == 1 and before[0]["new_value"] == "off" and before[0]["reason"]
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)):
            await switch(h, tags.CLOSE_CHECK, "on")
            await restart(h)
            await events.drain(h.ledger)
            assert not (await preview(h))["enabled"] and await audit(h) == before
            assert not await review_notices(h)


@pytest.mark.parametrize("name", [tags.ROLLING, tags.CLOSE_CHECK, tags.CLOSE_NOTICE])
async def test_current_desk_can_restore_with_reason_only(tmp_path, name):
    async with live(tmp_path, preview=False) as h:
        deadline = tags.timestamp(datetime.now(timezone.utc) + timedelta(days=2))
        if name == tags.ROLLING:
            await reviewed(h, h.desk, next_check=deadline)
        await change(h, "off")
        if name != tags.ROLLING:
            await change(h, "off", name)
        before = await audit(h, name)
        assert before[-1]["reason"] == ISSUE
        await restart(h)
        assert not (await preview(h))["enabled"]
        replacement = await rotate(h)
        with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
            await change(h, "on", name)
        for _ in range(2):
            await change(h, "on", name, caller=replacement, reason="  Repaired  ")
        rows = await audit(h, name)
        assert rows[:-1] == before
        row = rows[-1]
        assert (row["actor"], row["actor_generation"]) == (
            replacement["stream_id"], replacement["session_generation"])
        assert (row["old_value"], row["new_value"], row["reason"], row["ruling_message_id"]) == (
            "off", "on", "Repaired", None)
        assert await h.store.get(name) == "on"
        if name != tags.ROLLING:
            assert await h.store.get(tags.ROLLING) == "off"
        else:
            assert (await read_job(h))["deadline"] == deadline


async def test_restore_preserves_hold_and_optional_preview(tmp_path):
    async with live(tmp_path) as h:
        card = await suggest(h)
        assert (await send(h, tap(card, "keep_open")))["outcome"] == "held"
        hold = (await state(h))["hold"]
        await change(h, "off")
        active = await change(h, "on", reason="Recovered")
        assert active["reconciled"] == (await preview(h))["open_count"]
        restored = (await state(h))["hold"]
        assert restored["until"] == hold["until"]
        job = await read_job(h)
        await change(h, "on", reason="Recovered")
        assert await read_job(h) == job
        await change(h, "off")
        before = await audit(h)
        with pytest.raises(ValueError, match="thread_review_preview_changed"):
            await change(h, "on", expected_review="0" * 64)
        assert await audit(h) == before and not (await preview(h))["enabled"]


async def test_denials_are_atomic_and_other_settings_keep_their_rules(tmp_path):
    async with live(tmp_path, preview=False) as h:
        before = await audit(h)
        for fields in (dict(reason=" "), dict(caller=auth(h.source)),
                       dict(ruling_message_id="unknown")):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await change(h, "off", **fields)
        for name in (tags.STATUS_ENFORCEMENT, tags.HOME_DISCUSSIONS):
            with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
                await change(h, "enforce" if name == tags.HOME_DISCUSSIONS else "on", name)
        assert await audit(h) == before and (await preview(h))["enabled"]


async def owner_finish(h, thread, *, wait=False):
    import thread_lifecycle as lifecycle

    args = dict(request_id="end", expected_revision=(await command(h, "show", thread))["revision"],
                reason="Done", evidence="Finished")
    if wait:
        def fence(conn, sql):
            with conn:
                conn.execute(sql, (thread,))

        await h.store.submit(lambda c: fence(c, "INSERT INTO v2_chat_send_fences(request_id,thread_id) VALUES ('moving',?)"))
        pending = await command(h, "finish", thread, **args)
        assert pending["wait_code"] == "thread_pending_reply"
        intent = await h.store.read_feature(lambda c: lifecycle.waiting(c, thread))
        assert intent["actor"]["role"] == "operator"
        await h.store.submit(lambda c: fence(c, "DELETE FROM v2_chat_send_fences WHERE thread_id=?"))
        done = await lifecycle.repeat(h.ledger, intent)
    else:
        done = await command(h, "finish", thread, **args)
    assert done["state"] == "finished"
    assert (await command(h, "finish", thread, **args))["state"] == "finished"
    gap = await h.store.read_feature(lambda c: c.execute(
        "SELECT json_extract(decision_json,'$.review_gap') FROM v2_thread_lifecycle_events WHERE request_id='end'"
    ).fetchone()[0])
    assert gap == "opening proof"
    rows = (await h.composite.owed.request("list", {}, h.desk))["items"]
    item, = [r for r in rows if r.get("thread_id") == thread]
    assert done["duties"] == [item["owed_id"]]
    assert item["work"] == "review:" + thread and "opening" in item["label"]
    assert item["owed_id"] in item["command"]


@pytest.mark.parametrize("case", ["new", "upgrade", "assigned", "cleared", "merged", "retry"])
async def test_manual_open_can_finish_with_automatic_review(tmp_path, case):
    from test_thread_registry import OPERATOR
    from test_thread_review import merge, seat

    async with daemon(tmp_path) as h:
        h.desk, h.phones = await prepared(h)
        if case != "new":
            old = (await command(h, "open", title="Before upgrade", request_id="manual"))["thread_id"]
        if case in ("assigned", "cleared"):
            lead = await seat(h, "peer")
            await command(h, "lead.set", old, caller=h.desk, stream=lead[0])
            if case == "cleared":
                await command(h, "lead.clear", old)
        if case == "merged":
            await merge(h, OPERATOR, (await command(h, "open", title="Another"))["thread_id"], old)
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)):
            await restart(h)
        assert await h.store.get(tags.ROLLING) == "on"
        if case == "new":
            old = (await command(h, "open", title="By hand"))["thread_id"]
        await events.drain(h.ledger)
        await owner_finish(h, old, wait=case == "retry")
        assert await h.store.get(tags.CLOSE_CHECK) is None


@pytest.mark.parametrize("attempted", [False, True])
@pytest.mark.parametrize("manual", [False, True])
async def test_rename_cannot_clear_unknown_review_behind_a_full_page(tmp_path, monkeypatch, attempted, manual):
    import thread_composite

    async with daemon(tmp_path) as h:
        h.desk, h.phones = await prepared(h)
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)):
            await restart(h)
        assert await h.store.get(tags.CLOSE_CHECK) is None
        assert await h.store.get(tags.ROLLING) == "on"
        earlier = [(await command(h, "open", caller=h.desk, title=f"Earlier {i}"))["thread_id"]
                   for i in range(events.PAGE)]
        if manual:
            old = (await command(h, "open", title="No public origin"))["thread_id"]
        else:
            old = (await command(h, "open", caller=h.desk, title="Reviewable"))["thread_id"]
            original = thread_composite._sources

            def unavailable(conn, ledger, identity, **kwargs):
                if identity == old:
                    raise ValueError(thread_composite.UNAUTHORIZED)
                return original(conn, ledger, identity, **kwargs)

            monkeypatch.setattr(thread_composite, "_sources", unavailable)
        if attempted:
            for _ in range(3):
                await events.drain(h.ledger)
        failed = await h.store.read_feature(lambda c: dict(events.job(c, old)))
        assert bool(failed["failures"]) == attempted
        for i, thread in enumerate(earlier):
            await command(h, "rename", thread, title=f"Updated {i}")
        revised = await command(h, "rename", old, title="Same work")
        assert old in {item["thread_id"] for item in (await command(h, "due", caller=h.desk))["unknown"]}
        after = await h.store.read_feature(lambda c: dict(events.job(c, old)))
        assert (after["failures"], after["retry_at"]) == (failed["failures"], failed["retry_at"])
        with pytest.raises(ValueError, match=thread_composite.UNAUTHORIZED):
            await command(h, "finish", old, caller=h.desk, expected_revision=revised["revision"])
        await owner_finish(h, old)


async def test_only_missing_proof_can_pass_an_owner_finish(tmp_path, monkeypatch):
    import thread_duties as duties
    from test_thread_rolling import FINISH

    async with live(tmp_path, preview=False) as h:
        def failed(*args):
            raise ValueError(duties.enforcement.UNAVAILABLE) from OSError("read failed")

        monkeypatch.setattr(duties, "_unsaved", failed)
        with pytest.raises(ValueError, match=duties.enforcement.UNAVAILABLE):
            await command(h, "finish", h.thread)
        assert (await command(h, "show", h.thread))["state"] == "open"

        def missing(*args):
            raise ValueError(duties.enforcement.UNAVAILABLE)

        monkeypatch.setattr(duties, "_unsaved", missing)
        with pytest.raises(ValueError, match=duties.enforcement.UNAVAILABLE):
            await reviewed(h, h.desk, review=FINISH)
        assert (await command(h, "show", h.thread))["state"] == "open"
        assert not await h.store.read_feature(lambda c: duties.rows(c, h.ledger.composite_stream, h.thread))

        def no_write(*args):
            raise OSError("cannot save follow-up")

        monkeypatch.setattr(duties, "take", no_write)
        with pytest.raises(ValueError, match=duties.enforcement.UNAVAILABLE) as refused:
            await command(h, "finish", h.thread)
        assert isinstance(refused.value.__cause__, OSError)
        assert (await command(h, "show", h.thread))["state"] == "open"


async def test_missing_dependency_keeps_review_off(tmp_path):
    async with live(tmp_path, preview=False) as h:
        await change(h, "off")
        await change(h, "off", tags.CLOSE_CHECK)
        before = await audit(h)
        with pytest.raises(ValueError, match="thread_review_prerequisites"):
            await enable(h, await preview(h))
        assert await audit(h) == before and not (await preview(h))["enabled"]


@pytest.mark.parametrize("case", ["elapsed", "rebound", "filing-pass"])
async def test_hourly_problem_only_for_the_bound_desk(tmp_path, case, monkeypatch):
    async with live(tmp_path, preview=False) as h:
        await change(h, "off")
        stamp = (await audit(h))[-1]["created_at"]
        off = tags.instant(stamp)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return current.astimezone(tz)

        current = off
        monkeypatch.setattr(events, "datetime", Clock)

        async def tick(seconds):
            nonlocal current
            current = now = off + timedelta(seconds=seconds)
            if case == "filing-pass":
                await ThreadLedgerFiling(h.ledger).tick(now=now)
            else:
                await events.drain(h.ledger, now)

        await tick(3599)
        assert not await review_notices(h)
        await tick(3600)
        rows = await review_notices(h)
        assert len(rows) == 1, "missing hourly desk problem"
        first, = rows
        assert first["recipient_stream_id"] == h.desk["stream_id"]
        assert json.loads(first["metadata"])["root_generation"] == h.desk["session_generation"]
        assert ISSUE in first["body"] and stamp in first["body"] and tags.ROLLING in first["body"]
        key = first["notice_id"]
        assert await h.store.claim_outbound_notice(key, owner="queue", lease_s=30)
        recipient = dict(to_stream_id=h.desk["stream_id"],
                         notification_answer_generation=h.desk["session_generation"])

        async def check():
            await h.store.read_feature(lambda c: events.check_input(h.ledger, "queue", c, key, recipient))

        await check()
        if case == "rebound":
            replacement = await rotate(h)
            with pytest.raises(VerbError, match="thread_review_notice_stale"):
                await check()
            await tick(7200)
            _, fresh = await review_notices(h)
            assert fresh["recipient_stream_id"] == replacement["stream_id"]
            assert json.loads(fresh["metadata"])["root_generation"] == replacement["session_generation"]
        elif case == "elapsed":
            assert await h.store.complete_outbound_notice(key, owner="queue")
            await restart(h)
            await tick(7199)
            assert len(await review_notices(h)) == 1
            await tick(7200)
            await tick(7200)
            first_again, second = await review_notices(h)
            assert first_again["notice_id"] == key
            later = second["notice_id"]
            assert await h.store.claim_outbound_notice(later, owner="queue", lease_s=30)
            assert await h.store.complete_outbound_notice(later, owner="queue")
            await tick(5 * 3600)
            assert len(await review_notices(h)) == 3, "do not replay missed hours"
        if case != "rebound":
            await enable(h, await preview(h))
            if case == "filing-pass":
                with pytest.raises(VerbError, match="thread_review_notice_stale"):
                    await check()
            count = len(await review_notices(h))
            await tick(6 * 3600)
            assert sum(tags.ROLLING in row["body"] for row in await review_notices(h)) == count
        assert not h.phones.sent


async def test_legacy_off_without_audit_is_seen_once(tmp_path):
    async with daemon(tmp_path) as h:
        h.desk, h.phones = await prepared(h)
        # Prior versions could save an explicit off without recording an audit row.
        await h.store.put(tags.ROLLING, "off")
        await h.store.put(tags.CLOSE_CHECK, "on")
        assert not await audit(h)
        h.ledger.questions_path = str(tmp_path / "questions.db")
        with closing(NotificationStore(h.ledger.questions_path)):
            before = datetime.now(timezone.utc)
            await restart(h)
            rows = await audit(h)
            assert len(rows) == 1, "missing first observation of an existing off"
            row, = rows
            seen = tags.instant(row["created_at"])
            assert before <= seen <= datetime.now(timezone.utc)
            assert (row["old_value"], row["new_value"]) == ("off", "off")
            assert row["ruling_message_id"] is None and row["actor_generation"] is None
            assert row["actor"].startswith("system:")
            unknown = "original reason and time are unknown"
            assert "first seen" in row["reason"].lower() and unknown in row["reason"].lower()
            await restart(h)
            assert await h.store.get(tags.ROLLING) == "off" and not (await preview(h))["enabled"]
            await events.drain(h.ledger, seen + timedelta(seconds=3599))
            assert not await review_notices(h)
            due = seen + timedelta(hours=1)
            await events.drain(h.ledger, due)
            await restart(h)
            await events.drain(h.ledger, due)
            notice, = await review_notices(h)
            assert notice["recipient_stream_id"] == h.desk["stream_id"]
            assert json.loads(notice["metadata"])["root_generation"] == h.desk["session_generation"]
            body = notice["body"].lower()
            assert tags.ROLLING in body and unknown in body
            assert "first seen" in body and row["created_at"] in notice["body"]
            assert await audit(h) == rows and not h.phones.sent


@pytest.mark.parametrize("delivered_first", [False, True], ids=["unsent", "delivered"])
async def test_off_reminder_desk_handoff(tmp_path, monkeypatch, delivered_first):
    async with live(tmp_path, preview=False) as h:
        await change(h, "off")
        start = tags.instant((await audit(h))[-1]["created_at"])
        now = start + timedelta(hours=1)
        received = []

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        class Transport:
            async def tell(self, message):
                target = (message["to_stream_id"], message["_notification_answer_generation"])
                delivery = dict(to_stream_id=target[0], notification_answer_generation=target[1])
                await h.store.read_feature(lambda c: message["_thread_work_check"](
                    c, message["_outbound_notice_id"], delivery))
                received.append(target)
                return {"delivery_status": "delivered"}

        monkeypatch.setattr(events, "datetime", Clock)
        queue = OutboundNoticeQueue(h.store, Transport())
        queue.thread_ledger = h.ledger
        await events.drain(h.ledger, now)
        original, = await review_notices(h)
        key = original["notice_id"]
        if delivered_first:
            assert await queue.deliver_now(key)
        replacement = await rotate(h)
        if not delivered_first:
            assert not await queue.deliver_now(key)
            stale, = await review_notices(h)
            assert stale["terminal_reason"] == "thread_review_notice_stale"
            assert not received

        expected = h.desk if delivered_first else replacement
        for second in (3601, 3602, 7199):
            now = start + timedelta(seconds=second)
            await events.drain(h.ledger, now)
            for row in await review_notices(h):
                if not row["terminal_at"] and not row["delivered_at"]:
                    assert await queue.deliver_now(row["notice_id"])
            assert received == [(expected["stream_id"], expected["session_generation"])]
        assert not h.phones.sent


async def test_pending_defer_keeps_one_checkpoint_across_reactivation(tmp_path):
    async with live(tmp_path, preview=False) as h:
        due = datetime.now(timezone.utc) + timedelta(days=1)
        stamp = tags.timestamp(due)
        card = await suggest(h, {"kind": "defer", "reason": "Await parts", "due_at": stamp})
        assert card["due_at"] == (await read_job(h))["deadline"] == stamp
        await change(h, "off")
        await restart(h)
        await change(h, "on")
        assert (await read_job(h))["deadline"] == stamp
        with pytest.raises(ValueError, match="thread_revision_conflict"):
            await send(h, tap(card))
        await events.drain(h.ledger, due - timedelta(seconds=1))
        assert not await review_notices(h)
        await events.drain(h.ledger, due)
        await restart(h)
        await events.drain(h.ledger, due + timedelta(minutes=1))
        notice, = await review_notices(h)
        meta = json.loads(notice["metadata"])
        assert (meta["review"], meta["cause"], meta["thread_id"]) == ("deadline", stamp, h.thread)
        assert not h.phones.sent


@pytest.mark.parametrize("case", ["staging", "reactivated", "delivered", "released", "ambiguous", "lease-lost"])
async def test_off_warning_transport_handoff(tmp_path, monkeypatch, case):
    from comms import Comms, EventWatermark, _session_identity
    from receipt_proof import STALE_RECIPIENT
    from test_right_recipient import Panes
    from tmux_transport import RECIPIENT

    async with live(tmp_path, preview=False) as h:
        await change(h, "off")
        now = tags.instant((await audit(h))[-1]["created_at"]) + timedelta(hours=1)
        panes, sent, errors = Panes(), [], []
        old = h.desk["stream_id"]
        host, name = h.server.sessions.split(old)
        replacement = None
        panes.reopen(name)
        original_pane = panes.active[name]
        reservations = []

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        async def retire():
            nonlocal replacement
            replacement = await rotate(h)
            await h.store.mark_closed(host, name, closed_at=tags.timestamp(now), pane_status="pane_dead",
                                      close_kind="session_close", expected_generation=h.desk["session_generation"])
            panes.reopen(name)

            if case == "ambiguous":
                raise VerbError("paste_failed", "lost response after paste", phase="body_maybe_pasted")

        class Transport(Comms):
            # Synthetic hosts and panes, real Comms.tell reservation and settlement.
            async def _route(self, message):
                target = message["to_stream_id"]
                session = await self.store.fetch_session(*self.sessions.split(target))
                return dict(final_target=target, original_target=target, forwarded=False,
                            hops=[target], recipient=_session_identity(session)), message["message"]

            async def _deliver_tell(self, message, tell_id, route, body, digest):
                target = route["final_target"]
                recipient = self._fixed_recipient(message, route)
                generation = message["_notification_answer_generation"]

                async def reserve():
                    await self._prepare_answer_input(message, route, body, EventWatermark(target, 0, "reachable"))
                    receipt = await self.store.get_tell_delivery(tell_id)
                    delivery = receipt["delivery"]
                    reservations.append((target, delivery["delivery_status"], delivery["submission_attempts"]))

                token = RECIPIENT.set(recipient)
                try:
                    await panes.paste(recipient.name, body, before_body=reserve)
                except VerbError as exc:
                    errors.append(exc.code)
                    raise
                finally:
                    RECIPIENT.reset(token)
                sent.append((target, generation))
                return {"delivery_status": "delivered"}

        monkeypatch.setattr(events, "datetime", Clock)
        queue = OutboundNoticeQueue(h.store, Transport(h.store, h.server.sessions, h.ctl))
        queue.thread_ledger = h.ledger
        await events.drain(h.ledger, now)
        row, = await review_notices(h)
        key = row["notice_id"]
        if case == "lease-lost":
            assert await h.store.claim_outbound_notice(key, owner="lost", lease_s=30)

            def expire(conn):
                with conn:
                    conn.execute("UPDATE v2_outbound_notices SET lease_until=0 WHERE notice_id=?", (key,))

            await h.store.submit(expire)
            await retire()
            assert not await queue.deliver_now(key)
            assert not errors and not sent
        elif case == "delivered":
            assert await queue.deliver_now(key)
            await retire()
        else:
            # Lose the original recipient either side of the real reservation.
            reserved = case in ("released", "ambiguous")
            panes.at = "paste-buffer" if reserved else "load-buffer"
            panes.after = case != "released"
            panes.swap = retire
            assert not await queue.deliver_now(key)
            ambiguous = case == "ambiguous"
            assert errors == ["paste_failed" if ambiguous else STALE_RECIPIENT] and not sent
            assert reservations == ([(old, "proof_unavailable", 0)] if reserved else [])
            assert (await h.store.get_tell_delivery(key) is not None) == ambiguous
            assert len(panes.typed[original_pane]) == int(ambiguous)
        assert replacement
        if case == "reactivated":
            await change(h, "on", caller=replacement)
        first_hour = now
        for seconds in (1, 2, 3599):
            now = first_hour + timedelta(seconds=seconds)
            await events.drain(h.ledger, now)
            for notice in await review_notices(h):
                if not notice["terminal_at"] and not notice["delivered_at"]:
                    await queue.deliver_now(notice["notice_id"])
            expected = {"delivered": h.desk, "staging": replacement, "released": replacement}.get(case)
            assert sent == ([(expected["stream_id"], expected["session_generation"])] if expected else [])
            new_name = h.server.sessions.split(replacement["stream_id"])[1]
            inputs = panes.typed.get(panes.active.get(new_name), [])
            assert sum(tags.ROLLING in item for item in inputs) == int(expected == replacement)
        assert not h.phones.sent
