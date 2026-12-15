"""Report review cards at the daemon (report question cards spec, items 3, 5 and 6).

A report card is checked against the asset store when it is asked; a new publication of the
report clears it and tells the asker once; an answer for an old publication is refused; and a
report with an open card cannot be deleted.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from notification_answer_fixture import fixture
from test_typed_question_cards import OPERATOR, _ask

FIXTURE = Path(__file__).parent / "fixtures" / "typed_cards_report_v1.json"
ASKER = "fixture:v2-test"
PUBLISHER = "fixture:v2-fixture01"
ASSET = "host-migration-report"


class Reports:
    """The asset side, as Assets serves it to Notify."""

    def __init__(self):
        self.rows = {(PUBLISHER, ASSET): {"asset_id": ASSET, "host": "fixture", "session_name": "v2-fixture01",
                                          "content_type": "report", "revision": 1}}
        self.readers = {ASKER}

    async def report_row(self, stream_id, asset_id):
        return self.rows.get((stream_id, asset_id))

    async def report_may_read(self, asker, row):
        return asker in self.readers


def _case() -> dict:
    return copy.deepcopy(json.loads(FIXTURE.read_text())["cards"][0])


async def _ask_report(env, qid, case=None):
    notify, queue, comms, provider, sessions, store = env
    row = await store.fetch_session("fixture", "v2-test")
    return await notify.prompt(_ask(case or _case(), qid, producer=ASKER, generation=row["session_generation"]))


def _rule(reply):
    return reply.get("rule") or reply.get("error_code")


@pytest.mark.asyncio
async def test_a_current_report_the_asker_may_read_is_asked(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        env[0].report_assets = Reports()
        reply = await _ask_report(env, "q-report")
        assert reply["type"] == "prompt.ask.ok", reply
        assert reply["notification"]["question"]["card"]["report"]["revision"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("label, change, rule", [
    ("missing", lambda r: r.rows.clear(), "report_missing"),
    ("not a report", lambda r: r.rows[(PUBLISHER, ASSET)].update(content_type="dashboard-catalog"), "report_not_report"),
    ("not the asker's", lambda r: r.readers.clear(), "report_unauthorized"),
    ("published again", lambda r: r.rows[(PUBLISHER, ASSET)].update(revision=2), "report_stale"),
])
async def test_each_ask_time_check_refuses(tmp_path, label, change, rule):
    async with fixture(tmp_path, host="fixture") as env:
        reports = Reports()
        change(reports)
        env[0].report_assets = reports
        reply = await _ask_report(env, "q-report")
        assert reply.get("ok") is False and reply.get("rule") == rule, (label, reply)


@pytest.mark.asyncio
async def test_a_report_card_asked_before_the_assets_are_wired_is_refused(tmp_path):
    # main.py joins Notify to Assets after both are built; until then report_assets is None.
    async with fixture(tmp_path, host="fixture") as env:
        assert env[0].report_assets is None
        reply = await _ask_report(env, "q-report")
        assert reply.get("ok") is False and reply.get("rule") == "report_missing", reply
        assert await env[0]._db.call("list_agent_questions", open_only=True) == []


class Holding:
    """A lane ruling that holds every ask it is given."""

    def __init__(self):
        self.held = []

    async def question_row(self, *args):
        return None

    async def request_question(self, frozen, auth, *, spec_omitted):
        self.held.append(frozen["envelope"]["question_id"])
        return {"type": "prompt.ask.held", "ruling_request_id": "ruling-1", "ruling_state": "pending",
                "authority_stream_id": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("label, change, rule", [
    ("missing", lambda r: r.rows.clear(), "report_missing"),
    ("not a report", lambda r: r.rows[(PUBLISHER, ASSET)].update(content_type="dashboard-catalog"), "report_not_report"),
    ("not the asker's", lambda r: r.readers.clear(), "report_unauthorized"),
    ("published again", lambda r: r.rows[(PUBLISHER, ASSET)].update(revision=2), "report_stale"),
])
async def test_a_held_ask_is_checked_when_it_is_asked(tmp_path, label, change, rule):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        reports, rulings = Reports(), Holding()
        notify.report_assets, notify._lane_rulings = reports, rulings
        change(reports)
        reply = await _ask_report(env, "q-held")
        assert reply.get("ok") is False and reply.get("rule") == rule, (label, reply)
        assert rulings.held == [], "a card that fails its checks is not held for a ruling"
        notify.report_assets = Reports()
        held = await _ask_report(env, "q-held")
        assert held["type"] == "prompt.ask.held" and rulings.held == ["q-held"], held


@pytest.mark.asyncio
async def test_a_second_card_for_the_same_row_is_refused_and_a_replay_is_not(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        env[0].report_assets = Reports()
        assert (await _ask_report(env, "q-first"))["type"] == "prompt.ask.ok"
        replay = await _ask_report(env, "q-first")
        assert replay["type"] == "prompt.ask.ok", replay
        second = await _ask_report(env, "q-second")
        assert second.get("rule") == "report_card_open" and "q-first" in second.get("message", ""), second


@pytest.mark.asyncio
async def test_a_new_publication_clears_the_card_and_tells_the_asker_once(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify, queue, comms, provider, sessions, store = env
        reports = Reports()
        notify.report_assets = reports
        nid = (await _ask_report(env, "q-report"))["question"]["notification_id"]
        reports.rows[(PUBLISHER, ASSET)]["revision"] = 2
        assert await notify.report_published(PUBLISHER, ASSET, 2) == ["q-report"]
        question = await notify._db.call("get_agent_question", "q-report")
        assert question["state"] != "open"
        assert await notify.open_report_question(PUBLISHER, ASSET) is None
        assert await notify.report_published(PUBLISHER, ASSET, 2) == []
        await queue.drain_once(kinds=["notification_superseded"], force=True)
        pastes = [p for p in provider.pastes if "[notification.superseded]" in p]
        assert len(pastes) == 1
        assert pastes[0].splitlines()[-1] == f"[notification.superseded] notification_id={nid} asset_id={ASSET} revision=2"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["prompt.answer", "notification.resolve"])
async def test_an_answer_for_an_old_publication_is_refused_and_nothing_is_delivered(tmp_path, path):
    async with fixture(tmp_path, host="fixture") as env:
        notify, queue, comms, provider, sessions, store = env
        reports = Reports()
        notify.report_assets = reports
        nid = (await _ask_report(env, "q-report"))["question"]["notification_id"]
        # The publish has landed in the store but the card is not cleared yet: the answer races it.
        reports.rows[(PUBLISHER, ASSET)]["revision"] = 2
        if path == "prompt.answer":
            reply = await notify.prompt({"type": "prompt.answer", "request_id": "a", "question_id": "q-report",
                                         "_auth_context": OPERATOR, "selections": ["accept"]})
        else:
            reply = await notify.notification({"type": "notification.resolve", "request_id": "a", "notification_id": nid,
                                               "_auth_context": OPERATOR, "action_kind": "yes_no", "selections": ["accept"]})
        assert _rule(reply) == "report_stale", reply
        before = len(provider.pastes)
        await queue.drain_once(kinds=["notification_answer"], force=True)
        assert len(provider.pastes) == before
        assert (await notify._db.call("get_agent_question", "q-report"))["state"] == "open"


@pytest.mark.asyncio
async def test_the_three_answers_travel_as_today(tmp_path):
    async with fixture(tmp_path, host="fixture") as env:
        notify, queue, comms, provider, sessions, store = env
        notify.report_assets = Reports()
        for qid, extra, text in (("q-accept", {"selections": ["accept"]}, None),
                                 ("q-reject", {"selections": ["reject"], "custom_text": "The host table is out of date"},
                                  "The host table is out of date"),
                                 ("q-feedback", {"selections": ["feedback"], "custom_text": "3 comments"}, "3 comments")):
            nid = (await _ask_report(env, qid))["question"]["notification_id"]
            reply = await notify.notification({"type": "notification.resolve", "request_id": qid, "notification_id": nid,
                                               "_auth_context": OPERATOR, "action_kind": "resolved", **extra})
            assert reply["type"] == "notification.resolve.ok", reply
            answer = (await notify._db.call("get_agent_question", qid))["answer"]
            assert answer["selections"] == extra["selections"], answer
            # The stored text is the reason or the count; Accept stores none.
            assert answer["custom_text"] == text, answer
            before = len(provider.pastes)
            await queue.drain_once(kinds=["notification_answer"], force=True)
            assert len(provider.pastes) == before + 1, provider.pastes
            # What the asker receives: the selection, the same text, and no text line for Accept.
            lines = provider.pastes[-1].splitlines()
            assert f"answer={extra['selections'][0]}" in lines, lines
            texts = [line for line in lines if line.startswith("custom_text=")]
            assert texts == ([] if text is None else [f"custom_text={text}"]), lines
