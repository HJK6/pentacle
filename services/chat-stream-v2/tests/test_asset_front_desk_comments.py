"""The bound front desk may answer comments on any report without a thread, and nothing else."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import threading

import pytest

from assets import Assets
from test_assistant_composite_addressing import HOST, SEAT_A, SEAT_B, SENDER, _run
from test_report_cards_real_assets import _body

pytestmark = pytest.mark.usefixtures("schema_2")
REPORT = "closed-report"
OPERATOR = {"operator_authenticated": True, "operator_principal": "operator:test"}
V2_BODY = json.dumps({"schema_version": 2, "title": "Plan", "sections": [
    {"id": "s1", "title": "Findings", "blocks": [{"id": "b1", "type": "para", "runs": ["first"]}]}]})


@pytest.fixture
def schema_2(monkeypatch):
    monkeypatch.setenv("PENTACLE_REPORT_SCHEMA_2", "1")


def auth(h, stream=SEAT_A, **extra):
    return {"token_verified": True, "stream_id": stream, "session_generation": h.gen[stream], **extra}


@asynccontextmanager
async def closed_report(h, tmp_path, version=1):
    """SENDER's report with one operator comment; SENDER is closed and shares nothing with the desk."""
    assets = Assets(str(tmp_path / "assets.db"), sessions=h.sessions, fleet_hosts={HOST},
                    assistant_binding=h.composite.binding)
    await assets.start()
    try:
        published = await assets.asset({
            "type": "asset.publish", "request_id": "publish", "stream_id": SENDER, "asset_id": REPORT,
            "title": "Plan", "content_type": "report", "body": V2_BODY if version == 2 else _body(),
            "_auth_context": auth(h, SENDER)})
        assert published["type"] == "asset.publish.ok", published
        host, name = SENDER.split(":")
        await assets._call("add_comment", host=host, session_name=name, asset_id=REPORT, section_id="s1",
                           block_id="b1", body="Why?", author="operator", comment_id="c1")
        if version == 2:
            await sql(assets, "UPDATE asset_comments SET sent_revision=1")
        await h.store.mark_closed(host, name, closed_at="2026-12-13T00:00:00Z", pane_status="pane_dead",
                                  expected_generation=None)
        await h.sessions.refresh()
        yield assets
    finally:
        await assets.stop()


async def sql(assets, statement, *params):
    def op():
        with assets._store._lock, assets._store._conn as conn:
            return [dict(row) for row in conn.execute(statement, params).fetchall()]
    return await assets._run(op)


def request(h, verb, caller=None, **fields):
    return {"type": verb, "request_id": f"r-{verb}", "stream_id": SENDER, "asset_id": REPORT,
            "_auth_context": caller or auth(h), **fields}


def reply_to(h, caller=None, **fields):
    return request(h, "asset.comment.add", caller, **{
        "parent_comment_id": "c1", "comment_id": "r1", "body": "Fixed", "expected_revision": 1, **fields})


def resolve(h, caller=None, **fields):
    return request(h, "asset.comment.resolve", caller, **{"comment_id": "c1", "expected_revision": 1, **fields})


async def state(assets):
    tables = [row["name"] for row in await sql(assets, "SELECT name FROM sqlite_master WHERE type='table'")]
    return {name: await sql(assets, f"SELECT * FROM {name} ORDER BY rowid") for name in tables}


@pytest.mark.parametrize("version", [1, 2])
def test_the_desk_reads_replies_and_resolves_under_its_verified_name(tmp_path, version):
    async def journey(h):
        async with closed_report(h, tmp_path, version) as assets:
            got = await assets.asset(request(h, "asset.get"))
            assert got["type"] == "asset.get.ok" and got["asset"]["revision"] == 1, got
            listed = await assets.asset(request(h, "asset.comments.list"))
            assert [row["comment_id"] for row in listed["comments"]] == ["c1"]
            # Without a target the CLI names the caller's own seat.
            assert (await assets.asset(request(h, "asset.comments.list", stream_id=SEAT_A)))["type"].endswith(".ok")
            forged = {"author": "forged", "from_stream_id": SENDER, "resolved_by": "forged"}
            replied = await assets.asset(reply_to(h, **forged))
            assert replied["type"] == "asset.comment.add.ok", replied
            assert (replied["comment"]["author"], replied["comment"]["block_id"]) == (SEAT_A, "b1")
            assert (await assets.asset(reply_to(h, **forged)))["type"] == "asset.comment.add.ok"  # replay
            resolved = await assets.asset(resolve(h, note="done", **forged))
            assert resolved["comment"]["resolved_by"] == SEAT_A and resolved["comment"]["resolved"], resolved
            again = await assets.asset(resolve(h))
            assert again["error_code"] == "comment_already_resolved"
            audit = [json.loads(row["details"]) for row in await sql(
                assets, "SELECT * FROM desk_comment_audit ORDER BY rowid")]
            assert [(row["verb"], row["comment_id"], row["revision"]) for row in audit] == [
                ("asset.comment.add", "r1", 1), ("asset.comment.resolve", "c1", 1)]
            assert all(row["actor"] == {"kind": "front_desk", "identity": SEAT_A, "generation": h.gen[SEAT_A]}
                       and row["reason"] == "current_front_desk" for row in audit)
            shown = await assets.asset(request(h, "asset.comments.list", OPERATOR))
            assert [(row["comment_id"], row["author"]) for row in shown["comments"]] == [
                ("c1", "operator"), ("r1", SEAT_A)]
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("verb, fields", [
    ("asset.delete", {}),
    ("asset.comment.edit", {"comment_id": "c1", "body": "changed"}),
    ("asset.comment.delete", {"comment_id": "c1"}),
    ("asset.comment.add", {"section_id": "s1", "block_id": "b1", "body": "new root"}),
    ("asset.review.set", {"review_status": "approved"}),
    ("asset.review.submit", {"submit_id": "s", "question_id": "q"}),
    ("asset.section.accept", {"section_id": "s1", "accepted": True}),
    ("asset.comments.send_to_chat", {}),
    ("asset.read.set", {"read": True}),
])
def test_every_other_verb_stays_refused(tmp_path, version, verb, fields):
    async def journey(h):
        async with closed_report(h, tmp_path, version) as assets:
            before = await state(assets)
            refused = await assets.asset(request(h, verb, expected_revision=1, **fields))
            assert refused["error_code"] == "asset_unauthorized", refused
            assert await state(assets) == before
    _run(tmp_path, journey, front_desk=True)


def test_the_desk_cannot_replace_the_report(tmp_path):
    async def journey(h):
        async with closed_report(h, tmp_path) as assets:
            before = await state(assets)
            await assets.asset(request(h, "asset.publish", stream_id=SEAT_A, title="Mine", content_type="report",
                                       body=_body("mine")))
            assert (await state(assets))["assets"][0] == before["assets"][0]
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("message, code", [
    (lambda h: reply_to(h, auth(h, SEAT_B)), "asset_unauthorized"),  # an ordinary seat naming nobody
    (lambda h: reply_to(h, auth(h, SEAT_B), from_stream_id=SEAT_A, author=SEAT_A), "asset_unauthorized"),
    (lambda h: reply_to(h, {**auth(h), "session_generation": "older"}), "asset_unauthorized"),
    (lambda h: reply_to(h, {**auth(h), "token_verified": False}), "asset_unauthorized"),
    (lambda h: reply_to(h, auth(h, scope="read")), "asset_unauthorized"),
    (lambda h: reply_to(h, expected_revision=2), "report_stale"),
    (lambda h: {key: value for key, value in reply_to(h).items() if key != "expected_revision"},
     "report_needs_new_client"),
    (lambda h: reply_to(h, parent_comment_id="absent"), "comment_parent_invalid"),
    (lambda h: resolve(h, comment_id="absent"), "comment_not_found"),
    (lambda h: resolve(h, resolved=False), "comment_already_resolved"),
])
def test_unproved_callers_and_stale_or_unknown_targets_write_nothing(tmp_path, message, code):
    async def journey(h):
        async with closed_report(h, tmp_path) as assets:
            before = await state(assets)
            refused = await assets.asset(message(h))
            assert refused["error_code"] == code, refused
            assert await state(assets) == before
    _run(tmp_path, journey, front_desk=True)


def test_the_desk_gets_no_access_to_a_report_that_has_a_thread(tmp_path):
    async def journey(h):
        async with closed_report(h, tmp_path) as assets:
            await sql(assets, "UPDATE assets SET origin_thread_id='thread-1'")
            for message in (request(h, "asset.get"), reply_to(h), resolve(h)):
                assert (await assets.asset(message))["error_code"] == "asset_unauthorized"
    _run(tmp_path, journey, front_desk=True)


def test_authority_moves_with_the_desk(tmp_path):
    async def journey(h):
        async with closed_report(h, tmp_path) as assets:
            await h.move_to_b()
            for message in (request(h, "asset.get"), reply_to(h)):
                assert (await assets.asset(message))["error_code"] == "asset_unauthorized"
            replied = await assets.asset(reply_to(h, auth(h, SEAT_B)))
            assert replied["comment"]["author"] == SEAT_B
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("paused_at", ["before_fence", "before_commit"])
def test_a_write_paused_across_a_desk_change(tmp_path, monkeypatch, version, paused_at):
    """The change lands first and the old desk is refused, or it waits for the write to commit."""
    async def journey(h):
        async with closed_report(h, tmp_path, version) as assets:
            entered, resume = asyncio.Event(), asyncio.Event()

            async def pause():
                entered.set()
                await resume.wait()

            if paused_at == "before_fence":
                original = assets._is_front_desk

                async def checked(msg):
                    result = await original(msg)
                    await pause()
                    return result
                monkeypatch.setattr(assets, "_is_front_desk", checked)
            else:
                original = assets._fenced_call

                async def call(method, /, **kwargs):
                    await pause()
                    return await original(method, **kwargs)
                monkeypatch.setattr(assets, "_fenced_call", call)
            writing = asyncio.create_task(assets.asset(reply_to(h)))
            await asyncio.wait_for(entered.wait(), 5)
            moving = asyncio.create_task(h.move_to_b())
            if paused_at == "before_fence":
                await asyncio.wait_for(moving, 5)
            else:
                await asyncio.wait({moving}, timeout=0.2)
                assert not moving.done()
            resume.set()
            reply = await asyncio.wait_for(writing, 5)
            await asyncio.wait_for(moving, 5)
            written = await sql(assets, "SELECT author FROM asset_comments WHERE comment_id='r1'")
            if paused_at == "before_fence":
                assert reply["error_code"] == "asset_unauthorized" and written == []
            else:
                assert reply["type"] == "asset.comment.add.ok" and written == [{"author": SEAT_A}]
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("message", [reply_to, resolve])
def test_a_disconnect_during_the_write_keeps_the_desk_until_it_ends(tmp_path, monkeypatch, version, message):
    """The server cancels the request when its client goes; the store transaction still runs."""
    async def journey(h):
        async with closed_report(h, tmp_path, version) as assets:
            loop, entered, resume = asyncio.get_running_loop(), asyncio.Event(), threading.Event()
            original = assets._store.review_write

            def paused(*args, **kwargs):
                loop.call_soon_threadsafe(entered.set)
                assert resume.wait(5)
                return original(*args, **kwargs)
            monkeypatch.setattr(assets._store, "review_write", paused)
            writing = asyncio.create_task(assets.asset(message(h)))
            await asyncio.wait_for(entered.wait(), 5)
            writing.cancel()
            moving = asyncio.create_task(h.move_to_b())
            try:
                await asyncio.wait({moving, writing}, timeout=0.2)
                assert not moving.done() and not writing.done()
            finally:
                resume.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(writing, 5)
            [audit] = await sql(assets, "SELECT details FROM desk_comment_audit")
            assert json.loads(audit["details"])["actor"]["identity"] == SEAT_A
            await asyncio.wait_for(moving, 5)
            refused = await assets.asset(reply_to(h, comment_id="r2"))
            assert refused["error_code"] == "asset_unauthorized"
    _run(tmp_path, journey, front_desk=True)
