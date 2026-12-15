"""Report review cards over the real asset side (report question cards spec, items 3 and 5).

`test_report_question_cards.py` answers the card's asset questions with a stand-in. These tests
wire a real `Assets` over a temporary store to the fixture `Notify`, as `main.py` does
(`notify.report_assets = assets; assets.notify = notify`), and drive the real handlers: the
publish hook, the delete refusal and the read rule.
"""
from __future__ import annotations

import asyncio
import copy
import json
from contextlib import asynccontextmanager

import pytest

from assets import Assets
from notification_answer_fixture import fixture
from notify import Notify
from test_lifecycle_continuity import SOURCE, environment
from test_report_producer_principal import BRIEF, CUTOFF, SPEC, credentials, report_body as producer_body  # noqa: F401
from test_report_question_cards import ASSET, FIXTURE, _rule
from test_typed_question_cards import FUTURE, OPERATOR, _ask, _snooze

ASKER = "fixture:v2-test"
SPEC_B = "spec_report_b"
SPEC_C = "spec_report_c"


def _body(text: str = "first") -> str:
    return json.dumps({"schema_version": 1, "title": "Thoth migration report", "sections": [
        {"id": "s1", "title": "Findings", "status": "reference", "blocks": [
            {"id": "b1", "type": "para", "section_id": "s1", "runs": [text]}]}]})


async def _publish(assets, stream_id, text="first", *, asset_id=ASSET, spec_id=None):
    message = {"type": "asset.publish", "request_id": f"publish-{stream_id}-{text}", "stream_id": stream_id,
               "asset_id": asset_id, "title": "Thoth migration report", "content_type": "report", "body": _body(text)}
    if spec_id is not None:
        message["spec_id"] = spec_id
    return await assets.asset(message)


async def _delete(assets, stream_id, *, asset_id=ASSET):
    return await assets.asset({"type": "asset.delete", "request_id": "delete", "stream_id": stream_id,
                               "asset_id": asset_id, "_auth_context": OPERATOR})


def _card(stream_id, revision, *, asset_id=ASSET) -> dict:
    case = copy.deepcopy(json.loads(FIXTURE.read_text())["cards"][0])
    case["card"]["report"] = {**case["card"]["report"], "stream_id": stream_id, "asset_id": asset_id,
                              "revision": revision}
    return case


async def _ask_on(env, qid, stream_id, revision, *, asset_id=ASSET):
    notify, queue, comms, provider, sessions, store = env[:6]
    row = await store.fetch_session("fixture", "v2-test")
    return await notify.prompt(_ask(_card(stream_id, revision, asset_id=asset_id), qid, producer=ASKER,
                                    generation=row["session_generation"]))


@asynccontextmanager
async def wired(tmp_path):
    """The fixture Notify and a real Assets, wired the way the daemon wires them."""
    async with fixture(tmp_path, host="fixture") as env:
        notify, queue, comms, provider, sessions, store = env
        assets = Assets(str(tmp_path / "assets.db"), sessions=sessions)
        await assets.start()
        notify.report_assets = assets
        assets.notify = notify
        try:
            yield (*env, assets)
        finally:
            await assets.stop()


async def _share_spec(store, sessions, *spec_ids):
    await store.update_session("fixture", "v2-test", spec_ids=json.dumps(list(spec_ids)), spec_id=spec_ids[0])
    await sessions.refresh()


async def _published(assets, stream_id=ASKER, text="first", **kw) -> dict:
    reply = await _publish(assets, stream_id, text, **kw)
    assert reply["type"] == "asset.publish.ok", reply
    return reply["asset"]


@pytest.mark.asyncio
async def test_a_report_with_an_open_card_is_not_deleted_until_the_card_is_answered(tmp_path):
    async with wired(tmp_path) as env:
        notify, queue, comms, provider, sessions, store, assets = env
        record = await _published(assets)
        asked = await _ask_on(env, "q-delete", ASKER, record["revision"])
        assert asked["type"] == "prompt.ask.ok", asked
        refused = await _delete(assets, ASKER)
        assert refused.get("error_code") == "report_card_open", refused
        assert refused["question_id"] == "q-delete" and refused["title"] == _card(ASKER, 1)["title"], refused
        assert (await assets._call("find_assets_by_id", asset_id=ASSET)), "the refused delete left the row"
        # Later keeps the card open, so it keeps the report.
        assert (await notify.prompt(_snooze("q-delete", FUTURE)))["type"] == "prompt.snooze.ok"
        assert (await _delete(assets, ASKER)).get("error_code") == "report_card_open"
        nid = asked["question"]["notification_id"]
        answered = await notify.notification({"type": "notification.resolve", "request_id": "a", "notification_id": nid,
                                              "_auth_context": OPERATOR, "action_kind": "resolved",
                                              "selections": ["accept"]})
        assert answered["type"] == "notification.resolve.ok", answered
        deleted = await _delete(assets, ASKER)
        assert deleted["type"] == "asset.delete.ok", deleted
        assert not await assets._call("find_assets_by_id", asset_id=ASSET)


@pytest.mark.asyncio
async def test_publishing_again_clears_the_card_and_tells_the_asker_once(tmp_path):
    async with wired(tmp_path) as env:
        notify, queue, comms, provider, sessions, store, assets = env
        record = await _published(assets)
        assert record["revision"] == 1
        nid = (await _ask_on(env, "q-publish", ASKER, 1))["question"]["notification_id"]
        again = await _published(assets, text="second")
        assert again["revision"] == 2
        assert (await notify._db.call("get_agent_question", "q-publish"))["state"] != "open"
        assert await notify.open_report_question(ASKER, ASSET) is None
        await queue.drain_once(kinds=["notification_superseded"], force=True)
        lines = [p.splitlines()[-1] for p in provider.pastes if "[notification.superseded]" in p]
        assert lines == [f"[notification.superseded] notification_id={nid} asset_id={ASSET} revision=2"], lines
        # The old publication is gone: its card cannot be asked again, and the new one can.
        assert _rule(await _ask_on(env, "q-old", ASKER, 1)) == "report_stale"
        assert (await _ask_on(env, "q-new", ASKER, 2))["type"] == "prompt.ask.ok"


@pytest.mark.asyncio
async def test_an_unchanged_publish_does_not_clear_the_card(tmp_path, credentials):
    """The report producer's identical retry is the one publish the store treats as unchanged."""
    producer_stream = BRIEF
    asset_id = f"daily-report-{CUTOFF}"
    async with wired(tmp_path) as env:
        notify, queue, comms, provider, sessions, store, assets = env
        await _share_spec(store, sessions, SPEC)
        auth = {"service_authenticated": True, "service_actor": BRIEF}
        message = {"type": "asset.publish", "request_id": "p", "stream_id": BRIEF, "producer": BRIEF,
                   "title": f"Daily report {CUTOFF}", "content_type": "report", "body": producer_body(),
                   "tags": ["daily-report"], "asset_id": asset_id, "spec_id": SPEC, "_auth_context": auth}
        first = await assets.asset(message)
        assert first["type"] == "asset.publish.ok" and "unchanged" not in first, first
        asked = await _ask_on(env, "q-producer", producer_stream, 1, asset_id=asset_id)
        assert asked["type"] == "prompt.ask.ok", asked
        retry = await assets.asset({**message, "request_id": "retry"})
        assert retry["type"] == "asset.publish.ok" and retry["unchanged"] is True, retry
        assert (await notify._db.call("get_agent_question", "q-producer"))["state"] == "open"
        await queue.drain_once(kinds=["notification_superseded"], force=True)
        assert not [p for p in provider.pastes if "[notification.superseded]" in p]


@pytest.mark.asyncio
async def test_two_publishers_of_one_asset_id_get_separate_cards(tmp_path):
    other = "fixture:v2-other"
    async with wired(tmp_path) as env:
        notify, queue, comms, provider, sessions, store, assets = env
        await _share_spec(store, sessions, SPEC_B)
        await _published(assets, ASKER)
        await _published(assets, other, spec_id=SPEC_B)
        assert (await _ask_on(env, "q-own", ASKER, 1))["type"] == "prompt.ask.ok"
        assert (await _ask_on(env, "q-mate", other, 1))["type"] == "prompt.ask.ok"
        # A delete of one row names its own card and leaves the other row.
        refused = await _delete(assets, other)
        assert refused.get("error_code") == "report_card_open" and refused["question_id"] == "q-mate", refused
        # A publish of one row clears its card and leaves the other's.
        await _published(assets, ASKER, text="second")
        assert (await notify._db.call("get_agent_question", "q-own"))["state"] != "open"
        assert (await notify._db.call("get_agent_question", "q-mate"))["state"] == "open"
        assert (await _delete(assets, ASKER))["type"] == "asset.delete.ok"
        assert (await _delete(assets, other)).get("error_code") == "report_card_open"


@pytest.mark.asyncio
async def test_the_real_read_rule_accepts_a_spec_mate_and_refuses_a_stranger(tmp_path):
    async with wired(tmp_path) as env:
        notify, queue, comms, provider, sessions, store, assets = env
        await _share_spec(store, sessions, SPEC_B)
        await _published(assets, "fixture:v2-mate", spec_id=SPEC_B)
        await _published(assets, "fixture:v2-stranger", asset_id="stranger-report", spec_id=SPEC_C)
        accepted = await _ask_on(env, "q-mate", "fixture:v2-mate", 1)
        assert accepted["type"] == "prompt.ask.ok", accepted
        refused = await _ask_on(env, "q-stranger", "fixture:v2-stranger", 1, asset_id="stranger-report")
        assert _rule(refused) == "report_unauthorized", refused
        assert await notify._db.call("get_agent_question", "q-stranger") is None


@pytest.mark.asyncio
async def test_a_failing_publish_hook_does_not_fail_the_publish_and_the_next_ask_clears_the_card(tmp_path, caplog):
    async with wired(tmp_path) as env:
        notify, queue, comms, provider, sessions, store, assets = env
        await _published(assets)
        nid = (await _ask_on(env, "q-stale", ASKER, 1))["question"]["notification_id"]

        async def failing(*args):
            raise RuntimeError("detail-that-must-not-be-logged")
        working, notify.report_published = notify.report_published, failing
        with caplog.at_level("ERROR"):
            reply = await _publish(assets, ASKER, "second")
        assert reply["type"] == "asset.publish.ok" and reply["asset"]["revision"] == 2, reply
        assert "RuntimeError" in caplog.text and "detail-that-must-not-be-logged" not in caplog.text
        notify.report_published = working
        # The card for the old publication is still open: nothing has cleared it yet.
        assert (await notify._db.call("get_agent_question", "q-stale"))["state"] == "open"
        # The next ask for the report clears it, tells its asker once and is itself accepted.
        asked = await _ask_on(env, "q-fresh", ASKER, 2)
        assert asked["type"] == "prompt.ask.ok", asked
        assert (await notify._db.call("get_agent_question", "q-stale"))["state"] != "open"
        await queue.drain_once(kinds=["notification_superseded"], force=True)
        lines = [p.splitlines()[-1] for p in provider.pastes if "[notification.superseded]" in p]
        assert lines == [f"[notification.superseded] notification_id={nid} asset_id={ASSET} revision=2"], lines


def test_a_held_ask_whose_report_was_published_again_is_not_released(tmp_path):
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            source = await store.fetch_session("fixture-node", "source")
            assets = Assets(str(tmp_path / "assets.db"), sessions=sessions)
            await assets.start()
            notify = Notify(str(tmp_path / "notifications.db"), sessions=sessions, notice_store=store,
                            lane_rulings=server.lane_rulings)
            await notify.start()
            server.notify = notify
            notify.report_assets = assets
            assets.notify = notify
            try:
                record = (await _publish(assets, SOURCE))["asset"]
                case = _card(SOURCE, record["revision"])
                request = _ask(case, "q-held", producer=SOURCE, generation=source["session_generation"])
                frozen = {"envelope": request["envelope"], "actions": request["actions"], "severity": "info"}
                frozen["envelope"]["producer_session_generation"] = source["session_generation"]
                row = await server.lane_rulings._create(
                    action="question", key="q-held", intent=frozen, requester=SOURCE,
                    requester_generation=source["session_generation"],
                    binding=await server.lane_rulings.binding(), target=SOURCE, target_generation="", covered=True)
                rid = row["ruling_request_id"]
                await store.submit(lambda c: (c.execute(
                    "UPDATE v2_assistant_lane_rulings SET state='approved',ruling='approve' WHERE ruling_request_id=?",
                    (rid,)), c.commit()))
                # The report is published again while the ask waits for its ruling.
                assert (await _publish(assets, SOURCE, "second"))["asset"]["revision"] == 2
                await server.lane_rulings._release(row)
                released = await server.lane_rulings._fetch(rid)
                assert released["state"] == "release_blocked", released
                assert await notify._db.call("get_agent_question", "q-held") is None
                status = await notify.prompt({"type": "prompt.status", "request_id": "s", "question_id": "q-held",
                                              "_auth_context": {"token_verified": True, "stream_id": SOURCE,
                                                                "session_generation": source["session_generation"]}})
                assert status["state"] == "held" and status["ruling_state"] == "release_blocked", status
                assert "report_stale" in json.dumps(status), status
            finally:
                await server.lane_rulings.stop()
                await notify.stop()
                await assets.stop()
    asyncio.run(run())
