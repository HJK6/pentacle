"""A desk finish makes one card and one notification, and can never be held up by either."""

import asyncio
from contextlib import closing
from decimal import Decimal
import time
from types import SimpleNamespace

import pytest

import thread_finish_notice
import thread_tags as tags
from test_thread_brief import LANE
from test_thread_points import ready
from test_thread_post_wire import daemon
from test_thread_registry import OPERATOR, command
from test_thread_review import answered, cleanup, filed_lane, switch


PHONE = {"client_kind": "pentacle-mobile", "revoked_at": None, "scope": None}


class Phones:
    """The token table in pages of one row, the credentials and the transport."""
    credentials = {"phone": PHONE, "revoked": PHONE | {"revoked_at": "2026-12-01T00:00:00+00:00"},
                   "scoped": PHONE | {"scope": {"stream": "daff:assistant"}}, "desktop": PHONE | {"client_kind": "pentacle"}}

    def __init__(self, *items):
        self.items, self.sent, self.failing = items, [], False

    def scan(self, ExclusiveStartKey=0):
        following = ExclusiveStartKey + 1
        return {"Items": list(self.items[ExclusiveStartKey:following]),
                **({"LastEvaluatedKey": following} if following < len(self.items) else {})}

    def get_item(self, Key, ConsistentRead):
        assert ConsistentRead is True
        found = [item for item in self.items if item["push_token"] == Key["push_token"]]
        return {"Item": found[0]} if found else {}

    def load(self):
        return SimpleNamespace(credentials=self.credentials)

    def transport(self, url, body):
        if self.failing:
            raise OSError("offline")
        self.sent.append(body)
        return {"data": {"status": "ok"}}


def row(token, credential="phone", **fields):
    return {"push_token": token, "credential_id": credential, "active": True, "ttl": Decimal(int(time.time()) + 60), **fields}


async def settle():
    # A test that ended before its notice did leaves a task of its closed loop behind, which nobody ends any more.
    loop = asyncio.get_running_loop()
    while tasks := [task for task in thread_finish_notice._tasks if task.get_loop() is loop]:
        await asyncio.gather(*tasks)


def attach(h, *rows):
    phones = Phones(*rows)
    h.ledger.finish_push = thread_finish_notice.FinishPush(
        table_factory=lambda: phones, registry=phones, transport=phones.transport)
    return phones


async def prepared(h, *, on=True):
    desk = await ready(h)
    await filed_lane(h, desk)
    await answered(h)
    phones = attach(h, row("old", active=False), row("one"))
    h.composite.broadcast.reset_mock()
    await switch(h, tags.CLOSE_NOTICE, "on" if on else "off")
    return desk, phones


async def updates(h):
    import work_lane_updates

    return (await h.store.read_feature(lambda c: work_lane_updates.page(c, {"limit": 50})))["rows"]


@pytest.mark.asyncio
async def test_one_finish_makes_one_milestone_and_one_notification(tmp_path):
    async with daemon(tmp_path) as h:
        desk, phones = await prepared(h)
        revision = (await command(h, "show", h.thread))["revision"]
        for _ in range(2):
            result = await cleanup(h, desk, expected_revision=revision)
            await settle()
            assert result["state"] == "finished"
        text = "Thread closed: Points are numbered and filed"
        saved, = [item for item in await updates(h) if item["kind"] == "milestone"]
        assert (saved["text"], saved["thread_id"], saved["lane_id"]) == (text, h.thread, LANE)
        assert saved["update_id"] == f"lane-update:{LANE}:thread-finish:{h.thread}:close"
        assert phones.sent == [{"to": "one", "title": "Music composer", "body": text, "sound": "default",
                                "data": {"stream_id": h.ledger.composite_stream, "thread_id": h.thread}}]
        card, = [call.args[0]["event"] for call in h.composite.broadcast.await_args_list
                 if call.args[0].get("event", {}).get("publish_kind") == "lane_update"]
        assert card["raw"]["lane_update"]["thread_id"] == h.thread and card["raw"]["lane_update"]["kind"] == "milestone"

        # The desk's own update for the same finish is a no-op.
        def again(conn):
            from store_work_lanes import _apply_conn, lane_row_conn
            with conn:
                return _apply_conn(conn, stream_id=h.ledger.composite_stream, request_id="desk-own", operation="update",
                                   lane_id=LANE, expected=int(lane_row_conn(conn, LANE)["version"]) - 1,
                                   payload={"kind": "milestone", "summary": text,
                                            "source_id": f"thread-finish:{h.thread}:close"},
                                   actor=desk["stream_id"], generation=desk["session_generation"],
                                   binding_name=h.composite.config.name, env_binding=h.composite._env_binding(),
                                   digest="x", legacy_digest=None, fault=None)
        assert (await h.store.submit(again))["duplicate"] is True
        assert len([item for item in await updates(h) if item["kind"] == "milestone"]) == 1

        # Reopening sends nothing. A second finish is a new one.
        await cleanup_reopen(h, desk)
        assert len(phones.sent) == 1
        await cleanup(h, desk, key="again", reason="word " * 100)
        await settle()
        assert len(phones.sent) == 2 and len(phones.sent[1]["body"]) <= 280 and phones.sent[1]["body"].endswith("…")


async def cleanup_reopen(h, desk):
    revision = (await command(h, "show", h.thread))["revision"]
    await command(h, "reopen", h.thread, caller=desk, request_id="reopen", expected_revision=revision,
                  reason="More to say", ruling_message_id="ruling")
    await settle()


@pytest.mark.asyncio
async def test_a_failed_card_or_push_leaves_the_finish_alone(tmp_path, monkeypatch):
    async with daemon(tmp_path) as h:
        desk, phones = await prepared(h)
        phones.failing = True

        def broken(*args, **kwargs):
            raise ValueError("lane")
        monkeypatch.setattr(thread_finish_notice, "_lane_update", broken)
        assert (await cleanup(h, desk))["state"] == "finished"
        await settle()
        assert phones.sent == [] and await updates(h) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["off", "operator", "waiting"])
async def test_who_and_what_is_notified(tmp_path, case):
    async with daemon(tmp_path) as h:
        desk, phones = await prepared(h, on=case != "off")
        if case == "operator":
            revision = (await command(h, "show", h.thread))["revision"]
            await command(h, "finish", h.thread, request_id="own", reason="Done", evidence="Seen",
                          expected_revision=revision, caller=OPERATOR)
        elif case == "waiting":
            from test_thread_review import reviewed
            await reviewed(h, desk, keep_open=True)
            assert (await cleanup(h, desk))["wait_code"] == "thread_kept_open"
        else:
            await cleanup(h, desk)
        await settle()
        assert phones.sent == []
        assert [item for item in await updates(h) if item["kind"] == "milestone"] == []


@pytest.mark.asyncio
async def test_a_new_request_on_a_finished_thread_sends_nothing_more(tmp_path):
    async with daemon(tmp_path) as h:
        desk, phones = await prepared(h)
        for key in ("close", "revised"):
            assert (await cleanup(h, desk, key=key))["state"] == "finished"
            await settle()
        assert len(phones.sent) == 1
        assert len([item for item in await updates(h) if item["kind"] == "milestone"]) == 1


@pytest.mark.asyncio
async def test_a_thread_without_a_lane_sends_only_the_notification(tmp_path):
    from _shared.notifications_store import NotificationStore
    from test_thread_filing import set_stored_answer

    async with daemon(tmp_path) as h:
        desk = await ready(h)
        await answered(h)
        phones = attach(h, row("one"))
        await switch(h, tags.CLOSE_NOTICE, "on")
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        with closing(NotificationStore(h.ledger.questions_path)) as db:
            shown = await command(h, "show", h.thread, include_context=True)
            assert shown["filing"]["home_lane"] is None
            args = dict(thread_id=h.thread, reason="Nothing to file", evidence="Seen",
                        expected_revision=shown["revision"], ruling_id="q-close")
            proposal = await h.ledger.request("thread.proposal", dict(args, action="thread.finish"), desk)
            db.create_agent_question(envelope={**proposal["question"], "producer_stream_id": desk["stream_id"],
                                               "producer_session_generation": desk["session_generation"]})
            set_stored_answer(db, "q-close", {"actor_class": "direct_operator", "actor_verified": True,
                                              "selections": ["approve"]})
            assert (await h.ledger.request("thread.finish", args, desk))["state"] == "finished"
        await settle()
        assert [item["body"] for item in phones.sent] == ["Thread closed: Nothing to file"]
        assert await updates(h) == []


def test_only_current_registrations_of_the_operators_phones_are_used():
    phones = Phones(
        row("expired", ttl=Decimal(1)), row("no-ttl", ttl=None), row("off", active=False), row("stranger", "unknown"),
        {key: value for key, value in row("legacy").items() if key != "credential_id"},
        row("revoked", "revoked"), row("scoped", "scoped"), row("desktop", "desktop"), row("one"), row("two"), row("one"))
    push = thread_finish_notice.FinishPush(table_factory=lambda: phones, registry=phones, transport=phones.transport)
    notice = {"thread_id": "thr-1", "title": "Title", "text": "Thread closed: Done", "publication": None}
    assert asyncio.run(push(notice, stream_id="fixture:assistant")) == 2
    assert [item["to"] for item in phones.sent] == ["one", "two"]


@pytest.mark.parametrize("change", ["revoked", "signed-out", "expired", "gone", "unreadable"])
def test_each_phone_is_checked_again_right_before_its_notification(change):
    phones = Phones(row("one"), row("two", "second"), row("three"))
    phones.credentials = Phones.credentials | {"second": PHONE}
    first, second, third = phones.items
    send, get_item = phones.transport, phones.get_item

    def changes_after_the_first(url, body):
        if body["to"] == "one":
            if change == "revoked":
                phones.credentials["second"] = PHONE | {"revoked_at": "2026-12-23T00:00:00+00:00"}
            elif change == "signed-out":
                second["active"] = False
            elif change == "expired":
                second["ttl"] = Decimal(1)
            elif change == "gone":
                phones.items = (first, third)
            else:
                def unreadable(Key, ConsistentRead):
                    if Key["push_token"] == "two":
                        raise OSError("offline")
                    return get_item(Key, ConsistentRead)
                phones.get_item = unreadable
        return send(url, body)
    push = thread_finish_notice.FinishPush(table_factory=lambda: phones, registry=phones, transport=changes_after_the_first)
    notice = {"thread_id": "thr-1", "title": "Title", "text": "Thread closed: Done", "publication": None}
    assert asyncio.run(push(notice, stream_id="fixture:assistant")) == 2
    assert [item["to"] for item in phones.sent] == ["one", "three"]
