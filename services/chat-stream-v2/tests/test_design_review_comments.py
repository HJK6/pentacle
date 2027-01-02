"""Design review comments (spec_pentacle__design_review_anchored_comments_2026_12, Contract 1 to 13).

A real `Assets` over a temporary store is wired to the fixture `Notify` the way `main.py` wires
them, and every case drives the real wire handlers. All data is made up.
"""
from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
from contextlib import asynccontextmanager

import pytest

import thread_assets
from assets import Assets
from message_envelopes import match_message_envelope
from notification_answer_fixture import fixture
from test_typed_question_cards import OPERATOR, _ask, _cases, _deliver, _field, _answer_block, _seeded

ASKER = "fixture:v2-test"
STRANGER = "fixture:v2-stranger"
DESK = "fixture:v2-desk"
HANDLER = "fixture:v2-handler"
REVISION = "a" * 64
SCREENS = [
    {"view_id": "overview", "title": "Overview", "w": 1440, "h": 900},
    {"view_id": "detail", "title": "Project detail", "w": 1440, "h": 900},
]


@pytest.fixture(autouse=True)
def _isolated_design_library(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path / "no-library"))


def review_case(revision: str = REVISION) -> dict:
    case = _seeded(_cases()["review"])
    blob = case["card"]["design"]["screens"][0]["blob"]
    case["card"]["design"] = {"project_id": "fixture", "design_id": "weekly", "revision_id": revision,
                              "label": "revision 2", "screens": [{**s, "blob": blob} for s in SCREENS]}
    return case


def seat(stream_id: str = ASKER) -> dict:
    return {"stream_id": stream_id, "token_verified": True}


@asynccontextmanager
async def wired(tmp_path, *, path=None):
    async with fixture(tmp_path, host="fixture") as env:
        notify = env[0]
        frames: list[dict] = []

        async def broadcast(frame):
            frames.append(frame)

        assets = Assets(str(path or tmp_path / "assets.db"), sessions=env[4], broadcast=broadcast)
        await assets.start()
        notify.report_assets = assets
        assets.notify = notify
        try:
            yield (*env, assets, frames)
        finally:
            await assets.stop()


async def ask(env, qid: str, *, revision: str = REVISION) -> dict:
    notify, store = env[0], env[5]
    row = await store.fetch_session("fixture", "v2-test")
    reply = await notify.prompt(_ask(review_case(revision), qid, producer=ASKER,
                                     generation=row["session_generation"]))
    assert reply["type"] == "prompt.ask.ok", reply
    return reply


def aid(qid: str) -> str:
    return "design-review-" + qid


async def call(assets, verb: str, qid: str, auth=None, **fields) -> dict:
    return await assets.asset({"type": verb, "request_id": f"r-{verb}", "asset_id": aid(qid),
                               "_auth_context": auth or OPERATOR, **fields})


async def pin(assets, qid, body, view="overview", x=0.25, y=0.5, **fields):
    return await call(assets, "asset.comment.add", qid, block_id="new", body=body,
                      anchor={"v": 1, "view_id": view, "x": x, "y": y}, **fields)


async def listed(assets, qid, auth=None, **fields) -> dict:
    return await call(assets, "asset.comments.list", qid, auth, **fields)


def code(reply: dict) -> str | None:
    return reply.get("error_code")


async def resolve(notify, nid, **answer) -> dict:
    reply = await notify.notification({"type": "notification.resolve", "request_id": "answer", "notification_id": nid,
                                       "_auth_context": OPERATOR, "action_kind": "resolved", **answer})
    assert reply["type"] == "notification.resolve.ok", reply
    return reply


def rows(path) -> list[tuple]:
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT comment_id, block_id, body FROM asset_comments ORDER BY comment_id").fetchall()


# -- the binding ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_asking_creates_one_binding_and_a_replayed_ask_keeps_its_comments(tmp_path):
    async with wired(tmp_path) as env:
        assets = env[6]
        reply = await ask(env, "q-bind")
        assert reply["comments_asset_id"] == aid("q-bind")
        binding = await assets._call("design_binding", asset_id=aid("q-bind"))
        assert binding["stream_id"] == ASKER and binding["revision_id"] == REVISION and binding["pins"] == 0
        assert binding["screens"] == SCREENS
        assert (await pin(assets, "q-bind", "Move the date picker."))["type"] == "asset.comment.add.ok"
        again = await ask(env, "q-bind")
        assert again["comments_asset_id"] == aid("q-bind")
        listing = await listed(assets, "q-bind")
        assert [c["body"] for c in listing["comments"]] == ["Move the date picker."]
        with sqlite3.connect(tmp_path / "assets.db") as conn:
            assert conn.execute("SELECT COUNT(*) FROM design_review_bindings").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_a_failed_binding_write_still_delivers_the_question_and_first_use_repairs_it(tmp_path, monkeypatch):
    async with wired(tmp_path) as env:
        assets = env[6]

        async def broken(question):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(assets, "bind_design_review", broken)
        reply = await ask(env, "q-broken")
        assert "comments_asset_id" not in reply
        assert reply["notification"]["question"]["state"] == "open", "the question was still delivered"
        assert await assets._call("design_binding", asset_id=aid("q-broken")) is None
        monkeypatch.undo()
        listing = await listed(assets, "q-broken")
        assert listing["type"] == "asset.comments.list.ok", listing
        assert listing["design_review"] == {"schema_version": 1, "question_id": "q-broken",
                                            "revision_id": REVISION, "open": True}


@pytest.mark.asyncio
async def test_a_review_asked_before_bindings_gets_one_while_open_and_none_after_it_closes(tmp_path):
    async with wired(tmp_path) as env:
        notify, assets = env[0], env[6]
        notify.report_assets = None  # the daemon before this release
        open_one = await ask(env, "q-old-open")
        closed = await ask(env, "q-old-closed")
        notify.report_assets = assets
        assert "comments_asset_id" not in open_one
        await resolve(notify, closed["question"]["notification_id"], selections=["approve"])
        assert (await listed(assets, "q-old-open"))["design_review"]["open"] is True
        assert (await pin(assets, "q-old-open", "Works."))["type"] == "asset.comment.add.ok"
        assert code(await listed(assets, "q-old-closed")) == "design_review_unavailable"
        assert code(await pin(assets, "q-old-closed", "Late.")) == "design_review_unavailable"
        assert await assets._call("design_binding", asset_id=aid("q-old-closed")) is None


# -- who may read ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_seat_review_is_found_by_id_alone_and_listed_only_by_its_asker(tmp_path):
    async with wired(tmp_path) as env:
        assets = env[6]
        await ask(env, "q-seat")
        await pin(assets, "q-seat", "First.")
        for target in ({}, {"stream_id": STRANGER}, {"stream_id": "elsewhere:v2-x"}):
            reply = await listed(assets, "q-seat", **target)
            assert reply["type"] == "asset.comments.list.ok" and len(reply["comments"]) == 1, (target, reply)
        assert (await listed(assets, "q-seat", seat(ASKER)))["type"] == "asset.comments.list.ok"
        assert code(await listed(assets, "q-seat", seat(STRANGER))) == "asset_unauthorized"
        assert code(await listed(assets, "q-seat", {"stream_id": ASKER})) == "asset_unauthorized"  # no token


@pytest.mark.asyncio
async def test_a_front_desk_review_is_readable_by_the_asker_and_the_desk(tmp_path):
    async with wired(tmp_path) as env:
        notify, store, assets = env[0], env[5], env[6]

        async def binding():
            return {"stream_id": DESK, "generation": "g-desk"}

        notify._assistant_binding, notify._assistant_stream_id = binding, "fixture:assistant"
        row = await store.fetch_session("fixture", "v2-test")
        request = _ask(review_case(), "q-desk", producer=ASKER, generation=row["session_generation"])
        request["envelope"]["_assistant_composite_question_proxy"] = True
        request["_auth_context"]["assistant_composite_question_proxy"] = True
        reply = await notify.prompt(request)
        assert reply["type"] == "prompt.ask.ok" and reply["comments_asset_id"] == aid("q-desk"), reply
        await pin(assets, "q-desk", "Desk route.")
        for reader in (ASKER, DESK):
            assert len((await listed(assets, "q-desk", seat(reader)))["comments"]) == 1, reader
        assert code(await listed(assets, "q-desk", seat(STRANGER))) == "asset_unauthorized"


@pytest.mark.asyncio
async def test_a_thread_review_is_readable_by_the_asker_and_the_thread_handler(tmp_path, monkeypatch):
    """The thread ledger is stood in at the two lookups of `thread_assets` the rule uses."""
    async with wired(tmp_path) as env:
        notify, assets = env[0], env[6]
        case = review_case()
        request = _ask(case, "q-thread", producer=ASKER)
        request["envelope"]["producer_session_generation"] = "g-asker"
        question = await notify._db.call("create_agent_question", envelope=request["envelope"],
                                         actions=request["actions"], severity="info", origin_thread_id="thread-1")

        async def handler(ledger, origin, item):
            return {"stream_id": HANDLER, "generation": "g-h"} if origin == "thread-1" else None

        async def readable(ledger, origin, auth, **checks):
            return origin, {"stream_id": HANDLER, "generation": "g-h"}

        monkeypatch.setattr(thread_assets, "answer_handler", handler)
        monkeypatch.setattr(thread_assets, "authorized_handler", readable)
        assert question["origin_thread_id"] == "thread-1"
        await pin(assets, "q-thread", "Thread route.")
        for reader in (ASKER, HANDLER):
            assert len((await listed(assets, "q-thread", seat(reader)))["comments"]) == 1, reader
        assert code(await listed(assets, "q-thread", seat(STRANGER))) == "asset_unauthorized"


# -- the reserved id ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_publish_delete_alias_or_review_verb_reaches_a_reserved_id(tmp_path):
    async with wired(tmp_path) as env:
        assets = env[6]
        await ask(env, "q-reserved")
        await pin(assets, "q-reserved", "Keep me.")
        before = rows(tmp_path / "assets.db")
        report = json.dumps({"schema_version": 1, "title": "R", "sections": [{"id": "s", "title": "S",
                             "status": "reference", "blocks": [{"id": "b", "type": "para", "section_id": "s",
                                                               "runs": ["x"]}]}]})
        attempts = [
            {"type": "asset.publish", "stream_id": ASKER, "title": "x", "content_type": "report", "body": report},
            {"type": "asset.publish", "stream_id": ASKER, "title": "x", "content_type": "dashboard-catalog",
             "body": "{}"},
            {"type": "asset.publish", "stream_id": ASKER, "title": "x", "content_type": "other", "body": "x"},
            {"type": "asset.publish", "stream_id": ASKER, "spec_id": "spec_fixture", "title": "x",
             "content_type": "report", "body": report},
            {"type": "asset.delete", "stream_id": ASKER},
            {"type": "asset.get", "stream_id": ASKER},
            {"type": "asset.read.set", "stream_id": ASKER, "read": True},
            {"type": "asset.review.set", "stream_id": ASKER, "review_status": "approved"},
            {"type": "asset.comments.send_to_chat", "stream_id": ASKER},
            {"type": "asset.review.get", "stream_id": ASKER},
            {"type": "asset.section.accept", "stream_id": ASKER},
            {"type": "asset.review.submit", "stream_id": ASKER},
        ]
        for attempt in attempts:
            for auth in (OPERATOR, seat(ASKER)):
                for key in ("asset_id", "asset_id_arg"):
                    reply = await assets.asset({**attempt, "request_id": "x", key: aid("q-reserved"),
                                                "_auth_context": auth})
                    assert code(reply) == "asset_id_reserved", (attempt, key, reply)
        assert rows(tmp_path / "assets.db") == before
        assert len((await listed(assets, "q-reserved"))["comments"]) == 1


def test_the_store_itself_refuses_a_reserved_id(tmp_path):
    from _shared.assets_store import AssetStore
    from _shared.design_review import DesignReviewError
    store = AssetStore(tmp_path / "assets.db")
    try:
        with pytest.raises(DesignReviewError, match="asset_id_reserved"):
            store.publish_asset(host="h", session_name="s", stream_id="h:s", title="t", content_type="report",
                                body=json.dumps({"schema_version": 1, "title": "t", "sections": []}),
                                asset_id="design-review-q")
        with pytest.raises(DesignReviewError, match="asset_id_reserved"):
            store.delete_asset(host="h", session_name="s", asset_id="design-review-q")
        # A row an older daemon wrote at a reserved id is not reviewed either.
        store._conn.execute("""INSERT INTO assets (host, session_name, stream_id, asset_id, title, content_type,
            body, tags, producer, created_at, updated_at) VALUES ('h','s','h:s','design-review-q','t',
            'report','{}','[]','p','x','x')""")
        store._conn.commit()
        row = store.get_asset(host="h", session_name="s", asset_id="design-review-q")
        with pytest.raises(DesignReviewError, match="asset_id_reserved"):
            store.set_review_status(host="h", session_name="s", asset_id="design-review-q", review_status="approved")
        with pytest.raises(DesignReviewError, match="asset_id_reserved"):
            store.review_write(row, "operator", {"type": "asset.section.accept"}, None)
        with pytest.raises(DesignReviewError, match="asset_id_reserved"):
            store.submit_bound_review(row, "approved")
        assert store.get_asset(host="h", session_name="s", asset_id="design-review-q")["review_status"] == row["review_status"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_an_ordinary_row_at_the_id_blocks_the_binding_and_is_not_overwritten(tmp_path):
    path = tmp_path / "assets.db"
    async with wired(tmp_path) as env:
        assets = env[6]
        body = json.dumps({"schema_version": 1, "title": "t", "sections": []})
        with sqlite3.connect(path) as conn:  # written by an older daemon
            conn.execute("""INSERT INTO assets (host, session_name, stream_id, asset_id, title, content_type, body,
                tags, producer, created_at, updated_at) VALUES ('fixture','v2-test','fixture:v2-test',?, 't',
                'report', ?, '[]', 'p', 'x', 'x')""", (aid("q-taken"), body))
            conn.execute("""INSERT INTO asset_comments (comment_id, host, session_name, asset_id, section_id,
                block_id, excerpt, body, author, created_at, updated_at) VALUES ('c-old','fixture','v2-test',?,
                's','b','e','old comment','operator','x','x')""", (aid("q-taken"),))
        reply = await ask(env, "q-taken")
        assert "comments_asset_id" not in reply
        assert code(await listed(assets, "q-taken")) == "design_review_unavailable"
        assert code(await pin(assets, "q-taken", "No.")) == "design_review_unavailable"
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT title, body FROM assets").fetchall() == [("t", body)]
            assert conn.execute("SELECT body FROM asset_comments").fetchall() == [("old comment",)]
            assert conn.execute("SELECT COUNT(*) FROM design_review_bindings").fetchone()[0] == 0


# -- pins -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pins_are_numbered_by_the_server_and_hold_one_fixed_place(tmp_path):
    async with wired(tmp_path) as env:
        assets = env[6]
        await ask(env, "q-pins")
        first, second = await asyncio.gather(pin(assets, "q-pins", "A", x=0.1), pin(assets, "q-pins", "B", x=0.2))
        assert sorted([first["comment"]["block_id"], second["comment"]["block_id"]]) == ["pin-1", "pin-2"]
        one = first["comment"] if first["comment"]["block_id"] == "pin-1" else second["comment"]
        assert one["section_id"] == "overview" and one["excerpt"] == "Overview" and one["author"] == "operator"
        retry = await pin(assets, "q-pins", "C", view="detail", client_ref="tap-7")
        again = await pin(assets, "q-pins", "C", view="detail", client_ref="tap-7")
        assert retry["comment"] == again["comment"] and retry["comment"]["block_id"] == "pin-3"
        assert retry["comment"]["excerpt"] == "Project detail"
        appended = await call(assets, "asset.comment.add", "q-pins", block_id=one["block_id"], body="More")
        assert appended["comment"]["anchor"] == one["anchor"] == {"v": 1, "view_id": "overview", "x": 0.1, "y": 0.5}
        assert appended["comment"]["section_id"] == "overview"
        anchored = await call(assets, "asset.comment.add", "q-pins", block_id="pin-1", body="x",
                              anchor={"v": 1, "view_id": "overview", "x": 0.9, "y": 0.9})
        assert code(anchored) == "design_anchor_invalid"
        # Deleting a pin's first comment does not move it.
        await call(assets, "asset.comment.delete", "q-pins", comment_id=one["comment_id"])
        later = await call(assets, "asset.comment.add", "q-pins", block_id="pin-1", body="Still here")
        assert later["comment"]["anchor"] == one["anchor"]
        # Deleting its last comment, then appending, is refused; the number is not reused.
        for c in (await listed(assets, "q-pins"))["comments"]:
            if c["block_id"] == "pin-1":
                await call(assets, "asset.comment.delete", "q-pins", comment_id=c["comment_id"])
        assert code(await call(assets, "asset.comment.add", "q-pins", block_id="pin-1", body="x")) == "design_pin_gone"
        assert code(await call(assets, "asset.comment.add", "q-pins", block_id="pin-9", body="x")) == "design_pin_gone"
        assert (await pin(assets, "q-pins", "D"))["comment"]["block_id"] == "pin-4"


@pytest.mark.asyncio
async def test_the_thousandth_pin_is_refused(tmp_path):
    async with wired(tmp_path) as env:
        assets = env[6]
        await ask(env, "q-full")
        with sqlite3.connect(tmp_path / "assets.db") as conn:
            conn.execute("UPDATE design_review_bindings SET pins=998")
        assert (await pin(assets, "q-full", "Last"))["comment"]["block_id"] == "pin-999"
        before = rows(tmp_path / "assets.db")
        assert code(await pin(assets, "q-full", "Too many")) == "design_pins_full"
        assert rows(tmp_path / "assets.db") == before
        whole = await call(assets, "asset.comment.add", "q-full", section_id="design", block_id="whole", body="ok")
        assert whole["type"] == "asset.comment.add.ok"


@pytest.mark.asyncio
async def test_every_refusal_has_its_name_and_saves_nothing(tmp_path):
    async with wired(tmp_path) as env:
        notify, assets = env[0], env[6]
        await ask(env, "q-refuse")
        await pin(assets, "q-refuse", "Seed")
        good = {"v": 1, "view_id": "overview", "x": 0.5, "y": 0.5}
        bad_anchors = [None, "0.5,0.5", {}, {**good, "v": 2}, {**good, "v": True}, {**good, "v": "1"},
                       {**good, "x": -0.01}, {**good, "y": 1.01}, {**good, "x": float("nan")},
                       {**good, "x": float("inf")}, {**good, "x": True}, {**good, "x": "0.5"},
                       {**good, "x": 10 ** 400}, {**good, "y": -(10 ** 400)},
                       {**good, "label": "Date"}, {**good, "rect": {"x": 0, "y": 0, "w": 1, "h": 1}},
                       {k: v for k, v in good.items() if k != "y"}, {**good, "view_id": 3}]
        before = rows(tmp_path / "assets.db")
        for anchor in bad_anchors:
            reply = await call(assets, "asset.comment.add", "q-refuse", block_id="new", body="x", anchor=anchor)
            assert code(reply) == "design_anchor_invalid", (anchor, reply)
        for block in ("whole", "pin-1"):
            reply = await call(assets, "asset.comment.add", "q-refuse", block_id=block, section_id="design",
                               body="x", anchor=good)
            assert code(reply) == "design_anchor_invalid", block
        for block in ("", "pin-0", "pin-01", "pin-1000", "other", None):
            assert code(await call(assets, "asset.comment.add", "q-refuse", block_id=block, body="x")) \
                == "design_anchor_invalid", block
        assert code(await pin(assets, "q-refuse", "x", view="missing")) == "design_view_unknown"
        assert code(await call(assets, "asset.comment.add", "q-refuse", block_id="pin-5", body="x")) == "design_pin_gone"
        assert code(await call(assets, "asset.comment.add", "q-refuse", seat(ASKER), block_id="new", body="x",
                               anchor=good)) == "design_review_operator_only"
        assert code(await call(assets, "asset.comments.list", "q-missing")) == "design_review_unavailable"
        assert rows(tmp_path / "assets.db") == before
        # An anchor on any ordinary asset's comment is refused; report comments otherwise unchanged.
        report = json.dumps({"schema_version": 1, "title": "R", "sections": [{"id": "s1", "title": "S",
                             "status": "reference", "blocks": [{"id": "b1", "type": "para", "section_id": "s1",
                                                               "runs": ["text"]}]}]})
        published = await assets.asset({"type": "asset.publish", "request_id": "p", "stream_id": ASKER,
                                        "asset_id": "fixture-report", "title": "R", "content_type": "report",
                                        "body": report})
        assert published["type"] == "asset.publish.ok", published
        refused = await assets.asset({"type": "asset.comment.add", "request_id": "c", "stream_id": ASKER,
                                      "asset_id": "fixture-report", "section_id": "s1", "block_id": "b1",
                                      "body": "x", "anchor": good, "_auth_context": OPERATOR})
        assert code(refused) == "anchor_not_supported"
        assert rows(tmp_path / "assets.db") == before
        plain = await assets.asset({"type": "asset.comment.add", "request_id": "c", "stream_id": ASKER,
                                    "asset_id": "fixture-report", "section_id": "s1", "block_id": "b1",
                                    "body": "fine", "_auth_context": OPERATOR})
        assert plain["type"] == "asset.comment.add.ok" and "anchor" not in plain["comment"], plain


# -- writers and the answer --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_operators_write_and_only_while_open(tmp_path):
    async with wired(tmp_path) as env:
        notify, assets = env[0], env[6]
        await ask(env, "q-write")
        added = (await pin(assets, "q-write", "Mine"))["comment"]
        for verb, fields in (("asset.comment.add", {"block_id": "pin-1", "body": "x"}),
                             ("asset.comment.edit", {"comment_id": added["comment_id"], "body": "x"}),
                             ("asset.comment.delete", {"comment_id": added["comment_id"]})):
            for auth in (seat(ASKER), seat(STRANGER), {"operator_authenticated": True,
                                                       "operator_authority_source": "stream_token"}):
                assert code(await call(assets, verb, "q-write", auth, **fields)) == "design_review_operator_only"
        resolved = await call(assets, "asset.comment.resolve", "q-write", seat(ASKER),
                              comment_id=added["comment_id"], note="Done")
        assert resolved["comment"]["resolved"] and resolved["comment"]["resolved_by"] == ASKER
        assert code(await call(assets, "asset.comment.resolve", "q-write", seat(STRANGER),
                               comment_id=added["comment_id"])) == "asset_unauthorized"
        edited = await call(assets, "asset.comment.edit", "q-write", comment_id=added["comment_id"], body="Edited")
        assert edited["comment"]["body"] == "Edited" and edited["comment"]["anchor"] == added["anchor"]


@pytest.mark.parametrize("close", ["answer", "expire", "cancel"])
@pytest.mark.asyncio
async def test_writes_are_refused_once_the_review_closes_and_resolve_still_works(tmp_path, close):
    async with wired(tmp_path) as env:
        notify, assets = env[0], env[6]
        reply = await ask(env, "q-close")
        nid = reply["question"]["notification_id"]
        added = (await pin(assets, "q-close", "Before"))["comment"]
        if close == "answer":
            await resolve(notify, nid, custom_text="1 comment")
        elif close == "expire":
            assert await notify._db.call("expire_open_question", nid, reason="expired")
        else:
            cancelled = await notify.prompt({"type": "prompt.cancel", "request_id": "c", "question_id": "q-close",
                                             "_auth_context": OPERATOR})
            assert cancelled["type"] == "prompt.cancel.ok", cancelled
        before = rows(tmp_path / "assets.db")
        assert code(await pin(assets, "q-close", "After")) == "design_review_closed"
        assert code(await call(assets, "asset.comment.edit", "q-close", comment_id=added["comment_id"],
                               body="x")) == "design_review_closed"
        assert code(await call(assets, "asset.comment.delete", "q-close",
                               comment_id=added["comment_id"])) == "design_review_closed"
        assert rows(tmp_path / "assets.db") == before
        listing = await listed(assets, "q-close", seat(ASKER))
        assert listing["design_review"]["open"] is False and len(listing["comments"]) == 1
        done = await call(assets, "asset.comment.resolve", "q-close", seat(ASKER), comment_id=added["comment_id"])
        assert done["comment"]["resolved"] is True


@pytest.mark.asyncio
async def test_the_answer_hook_only_counts_and_the_binding_stays_open_until_the_answer_is_recorded(tmp_path):
    """Contract 11: the answer is recorded first. Counting writes nothing."""
    async with wired(tmp_path) as env:
        assets = env[6]
        await ask(env, "q-race")
        await pin(assets, "q-race", "Counted")
        assert assets.design_answered("q-race", {"custom_text": "9 comments"}) == ("1 comment", 1)
        assert (await assets._call("design_binding", asset_id=aid("q-race")))["answered_at"] is None
        assert (await pin(assets, "q-race", "Still open"))["type"] == "asset.comment.add.ok"


@pytest.mark.asyncio
async def test_a_failed_answer_commit_leaves_the_question_and_its_comments_open(tmp_path, monkeypatch):
    import _shared.notifications_store as store_module
    async with wired(tmp_path) as env:
        notify, assets = env[0], env[6]
        nid = (await ask(env, "q-fail"))["question"]["notification_id"]
        await pin(assets, "q-fail", "Before")
        real = store_module.json
        armed = {"on": True}

        class FailingJson:
            def __getattr__(self, name):
                return getattr(real, name)

            def dumps(self, value, *args, **kwargs):
                # The resolution is serialised after the hook and before the answer transaction.
                if armed["on"] and isinstance(value, dict) and value.get("custom_text") == "1 comment":
                    armed["on"] = False
                    raise OSError("synthetic disk failure")
                return real.dumps(value, *args, **kwargs)

        monkeypatch.setattr(store_module, "json", FailingJson())
        # The failure escapes the handler; the server's one error boundary answers it as internal_error.
        with pytest.raises(OSError, match="synthetic disk failure"):
            await notify.notification({"type": "notification.resolve", "request_id": "a", "notification_id": nid,
                                       "_auth_context": OPERATOR, "action_kind": "resolved",
                                       "custom_text": "1 comment"})
        assert armed["on"] is False
        assert (await notify._db.call("get_agent_question", "q-fail"))["state"] == "open"
        assert (await listed(assets, "q-fail"))["design_review"]["open"] is True
        assert (await pin(assets, "q-fail", "After the failure"))["type"] == "asset.comment.add.ok"
        answered = await resolve(notify, nid, custom_text="1 comment")
        assert answered["notification"]["question"]["answer"]["custom_text"] == "2 comments"
        assert code(await pin(assets, "q-fail", "Late")) == "design_review_closed"


@pytest.mark.asyncio
async def test_after_a_restart_the_recorded_answer_closes_the_binding_on_first_use(tmp_path):
    path = tmp_path / "assets.db"
    async with wired(tmp_path, path=path) as env:
        notify, assets = env[0], env[6]
        nid = (await ask(env, "q-boot"))["question"]["notification_id"]
        await pin(assets, "q-boot", "Kept")
        await resolve(notify, nid, custom_text="1 comment")
        await assets.stop()
        with sqlite3.connect(path) as conn:  # as if the daemon stopped before touching the binding again
            conn.execute("UPDATE design_review_bindings SET answered_at=NULL")
        again = Assets(str(path), sessions=env[4])
        await again.start()
        notify.report_assets, again.notify = again, notify
        try:
            assert code(await pin(again, "q-boot", "After restart")) == "design_review_closed"
            listing = await listed(again, "q-boot", seat(ASKER))
            assert listing["design_review"]["open"] is False and [c["body"] for c in listing["comments"]] == ["Kept"]
            assert (await again._call("design_binding", asset_id=aid("q-boot")))["answered_at"] is not None
        finally:
            await again.stop()


def _hold(monkeypatch, store, method):
    """Pause one store call on its worker thread until released; returns (entered, release)."""
    import threading
    entered, release = threading.Event(), threading.Event()
    real = getattr(store, method)

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10), "held write was never released"
        return real(*args, **kwargs)

    monkeypatch.setattr(store, method, held)
    return entered, release


async def _entered(event):
    for _ in range(200):
        if event.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the write never reached the store")


@pytest.mark.parametrize("close", ["answer", "approve", "expire", "cancel"])
@pytest.mark.asyncio
async def test_a_write_in_flight_finishes_before_any_answer_cancellation_or_expiry(tmp_path, monkeypatch, close):
    """The question is checked and the comment written under one lock: a terminal change waits for it,
    and an answer counts it."""
    async with wired(tmp_path) as env:
        notify, assets = env[0], env[6]
        nid = (await ask(env, "q-flight"))["question"]["notification_id"]
        entered, release = _hold(monkeypatch, assets._store, "design_comment")
        write = asyncio.create_task(pin(assets, "q-flight", "In flight"))
        await _entered(entered)
        if close == "answer":
            ending = asyncio.create_task(resolve(notify, nid, custom_text="0 comments"))
        elif close == "approve":
            ending = asyncio.create_task(resolve(notify, nid, selections=["approve"]))
        elif close == "expire":
            ending = asyncio.create_task(notify._db.call("expire_open_question", nid, reason="expired"))
        else:
            ending = asyncio.create_task(notify.prompt({"type": "prompt.cancel", "request_id": "c",
                                                        "question_id": "q-flight", "_auth_context": OPERATOR}))
        await asyncio.sleep(0.2)
        assert not ending.done(), "the terminal change waited for the write"
        release.set()
        assert (await write)["type"] == "asset.comment.add.ok"
        ended = await ending
        if close == "answer":
            assert ended["notification"]["question"]["answer"]["custom_text"] == "1 comment"
        assert code(await pin(assets, "q-flight", "After")) == "design_review_closed"
        assert len((await listed(assets, "q-flight"))["comments"]) == 1


@pytest.mark.asyncio
async def test_a_due_deadline_closes_the_review_before_the_expiry_sweep_runs(tmp_path):
    async with wired(tmp_path) as env:
        notify, assets = env[0], env[6]
        nid = (await ask(env, "q-due"))["question"]["notification_id"]
        await pin(assets, "q-due", "Before")
        with sqlite3.connect(tmp_path / "notifications.db") as conn:
            conn.execute("UPDATE notifications SET expires_at='2000-01-01T00:00:00Z' WHERE notification_id=?", (nid,))
        assert code(await pin(assets, "q-due", "Past the deadline")) == "design_review_closed"
        assert (await listed(assets, "q-due"))["design_review"]["open"] is False


@pytest.mark.asyncio
async def test_a_repair_waits_for_the_answer_or_goes_first_and_never_uses_stale_open_state(tmp_path, monkeypatch):
    async with wired(tmp_path) as env:
        notify, assets = env[0], env[6]
        nid = (await ask(env, "q-mend"))["question"]["notification_id"]
        with sqlite3.connect(tmp_path / "assets.db") as conn:  # an interrupted ask
            conn.execute("DELETE FROM design_review_bindings")
        entered, release = _hold(monkeypatch, assets._store, "bind_design_review")
        write = asyncio.create_task(pin(assets, "q-mend", "Repaired"))
        await _entered(entered)
        ending = asyncio.create_task(resolve(notify, nid, custom_text="0 comments"))
        await asyncio.sleep(0.2)
        assert not ending.done()
        release.set()
        assert (await write)["type"] == "asset.comment.add.ok"
        assert (await ending)["notification"]["question"]["answer"]["custom_text"] == "1 comment"
        # Answered with no binding at all: nothing is repaired afterwards.
        late = await ask(env, "q-late")
        with sqlite3.connect(tmp_path / "assets.db") as conn:
            conn.execute("DELETE FROM design_review_bindings WHERE question_id='q-late'")
        await resolve(notify, late["question"]["notification_id"], custom_text="2 comments")
        assert code(await pin(assets, "q-late", "Too late")) == "design_review_unavailable"
        assert code(await listed(assets, "q-late")) == "design_review_unavailable"


@pytest.mark.asyncio
async def test_a_retry_after_its_comment_was_deleted_replays_the_first_result(tmp_path):
    path = tmp_path / "assets.db"
    async with wired(tmp_path, path=path) as env:
        notify, assets = env[0], env[6]
        await ask(env, "q-ref")
        first = (await pin(assets, "q-ref", "Lost ack", client_ref="ref-lost"))["comment"]
        await call(assets, "asset.comment.delete", "q-ref", comment_id=first["comment_id"])
        again = (await pin(assets, "q-ref", "Lost ack", client_ref="ref-lost"))["comment"]
        assert again == first
        assert (await listed(assets, "q-ref"))["comments"] == []
        await assets.stop()
        restarted = Assets(str(path), sessions=env[4])
        await restarted.start()
        notify.report_assets, restarted.notify = restarted, notify
        try:
            assert (await pin(restarted, "q-ref", "Lost ack", client_ref="ref-lost"))["comment"] == first
            assert (await listed(restarted, "q-ref"))["comments"] == []
            assert (await pin(restarted, "q-ref", "A new pin"))["comment"]["block_id"] == "pin-2"
        finally:
            await restarted.stop()


@pytest.mark.asyncio
async def test_roles_as_the_connection_marks_them(tmp_path):
    """The auth contexts `Server._auth_context` gives each kind of connection."""
    async with wired(tmp_path) as env:
        assets = env[6]
        await ask(env, "q-roles")
        added = (await pin(assets, "q-roles", "Mine"))["comment"]
        scoped = {"operator_authenticated": False, "scoped_principal": True, "scope": {"stream": ASKER},
                  "scope_stream": ASKER, "stream_id": ASKER, "token_verified": True}
        service = {"service_authenticated": True, "service_actor": "fixture-service", "stream_id": ASKER,
                   "token_verified": True}
        token_operator = {"operator_authenticated": True, "operator_authority_source": "stream_token",
                          "stream_id": ASKER, "token_verified": True}
        for auth, read in ((seat(ASKER), "ok"), (scoped, "asset_unauthorized"), (service, "asset_unauthorized"),
                           (token_operator, "ok"), (seat(STRANGER), "asset_unauthorized"), (OPERATOR, "ok")):
            reply = await listed(assets, "q-roles", auth)
            assert (reply["type"] == "asset.comments.list.ok") == (read == "ok") and (read == "ok" or code(reply) == read), auth
        for auth in (seat(ASKER), scoped, service, token_operator):
            assert code(await call(assets, "asset.comment.delete", "q-roles", auth,
                                   comment_id=added["comment_id"])) == "design_review_operator_only", auth


@pytest.mark.asyncio
async def test_roles_at_the_connection_boundary_for_a_review_answered_through_the_front_desk(tmp_path):
    """The real `Server` dispatch makes each auth context: seats by stream token, the operator and a
    scoped credential by connection trust. The answer goes to the desk, so the desk is the receiving seat."""
    import hashlib
    from _shared.operator_auth import ConnectionTrust
    from main import assemble_server
    from store import STREAM_TOKEN_HASH_VERSION

    async with wired(tmp_path) as env:
        notify, sessions, store, assets = env[0], env[4], env[5], env[6]

        async def binding():
            return {"stream_id": DESK, "generation": "g-desk"}

        notify._assistant_binding, notify._assistant_stream_id = binding, "fixture:assistant"
        row = await store.fetch_session("fixture", "v2-test")
        request = _ask(review_case(), "q-wire", producer=ASKER, generation=row["session_generation"])
        request["envelope"]["_assistant_composite_question_proxy"] = True
        request["_auth_context"]["assistant_composite_question_proxy"] = True
        assert (await notify.prompt(request))["type"] == "prompt.ask.ok"
        tokens = {}
        for stream in (ASKER, DESK, STRANGER):
            name = stream.split(":")[1]
            if stream != ASKER:
                await sessions.open("fixture", name, provider="codex", visibility="visible")
            tokens[stream] = f"synthetic-{name}-token"
            assert await store.grant_stream_token("fixture", name, hashlib.sha256(tokens[stream].encode()).hexdigest(),
                                                  STREAM_TOKEN_HASH_VERSION) == "ok"
        server = assemble_server(store=store, sessions=sessions, local_host="fixture")
        server.handlers.update(assets.wire_handlers())
        credential = "00000000-0000-4000-8000-0000000000d1"

        class Peer:
            remote_address = ("192.0.2.10", 12345)

        def peer(trusted=False, **scope):
            connection = Peer()
            if trusted:
                server._connection_trust[connection] = ConnectionTrust(
                    transport="v2", client_kind="pentacle", operator_trusted=True, credential_id=credential, **scope)
            return connection

        async def wire(connection, verb, stream=None, **fields):
            msg = {"type": verb, "request_id": f"w-{verb}", "asset_id": aid("q-wire"), **fields}
            if stream:
                msg.update(from_stream_id=stream, stream_token=tokens[stream])
            return (await server._dispatch(json.dumps(msg), websocket=connection))[0]

        operator = peer(trusted=True)
        added = await wire(operator, "asset.comment.add", block_id="new", body="Operator pin.",
                           anchor={"v": 1, "view_id": "overview", "x": 0.4, "y": 0.6})
        assert added["type"] == "asset.comment.add.ok", added
        comment_id = added["comment"]["comment_id"]
        scoped = peer(trusted=True, scope={"kind": "stream", "stream_id": ASKER})
        for stream in (ASKER, DESK):
            listing = await wire(peer(), "asset.comments.list", stream)
            assert listing["type"] == "asset.comments.list.ok" and len(listing["comments"]) == 1, (stream, listing)
            assert code(await wire(peer(), "asset.comment.add", stream, block_id="whole",
                                   body="A seat may not write.")) == "design_review_operator_only", stream
        assert code(await wire(peer(), "asset.comments.list", STRANGER)) == "asset_unauthorized"
        # A scoped credential is never an operator and is not one of the review's seats.
        assert (await wire(scoped, "asset.comments.list"))["type"] != "asset.comments.list.ok"
        assert (await wire(scoped, "asset.comment.delete", comment_id=comment_id))["type"] != "asset.comment.delete.ok"
        spoof = await wire(peer(), "asset.comment.delete", comment_id=comment_id,
                           _auth_context={"operator_authenticated": True})
        assert spoof["type"] != "asset.comment.delete.ok", spoof
        resolved = await wire(peer(), "asset.comment.resolve", DESK, comment_id=comment_id)
        assert resolved["type"] == "asset.comment.resolve.ok" and resolved["comment"]["resolved_by"] == DESK, resolved
        listing = await wire(operator, "asset.comments.list")
        assert [c["body"] for c in listing["comments"]] == ["Operator pin."], listing


@pytest.mark.asyncio
async def test_feedback_carries_the_stored_count_and_other_answers_are_unchanged(tmp_path):
    async with wired(tmp_path) as env:
        notify, assets = env[0], env[6]
        nid = (await ask(env, "q-count"))["question"]["notification_id"]
        for n in range(4):
            await pin(assets, "q-count", f"Pin {n}", x=n / 4)
        await call(assets, "asset.comment.add", "q-count", section_id="design", block_id="whole", body="Whole")
        answered = await resolve(notify, nid, custom_text="3 comments", submit=True)
        assert answered["notification"]["question"]["answer"]["custom_text"] == "5 comments"
        lines = _answer_block(await _deliver(env[:6], nid))
        assert _field(lines, "custom_text") == "5 comments"
        # The agent learns where to read them, also beside an approval or other words, and only when there are any.
        assert _field(lines, "comments") == f"5, read them with: agent-orch asset comments {aid('q-count')}"
        assert (await notify._db.call("get_agent_question", "q-count"))["answer"]["custom_text"] == "5 comments"
        # The same answer sent again is a replay, not a conflict.
        assert (await resolve(notify, nid, custom_text="3 comments", submit=True))["replayed"] is True
        # The phone's answer path counts the same way.
        reply = await ask(env, "q-phone")
        await pin(assets, "q-phone", "Only one")
        sent = await notify.prompt({"type": "prompt.answer", "request_id": "p", "question_id": "q-phone",
                                    "text": "2 comments", "_auth_context": OPERATOR})
        assert sent["type"] == "prompt.answer.ok", sent
        assert sent["question"]["answer"]["custom_text"] == "1 comment"
        await _deliver(env[:6], reply["question"]["notification_id"])
        # Free text is kept as typed; approve is unchanged and leaves comments readable. Both name the comments.
        for qid, comment, answer in (("q-free", "Something", {"custom_text": "3 comments, see the date"}),
                                     ("q-approve", "Fine anyway", {"selections": ["approve"]}),
                                     ("q-bare", None, {"selections": ["approve"]})):
            asked = (await ask(env, qid))["question"]["notification_id"]
            if comment:
                await pin(assets, qid, comment)
            kept = (await resolve(notify, asked, **answer))["notification"]["question"]["answer"]
            assert {key: kept[key] for key in answer} == answer
            paste = await _deliver(env[:6], asked)
            assert match_message_envelope(paste)["kind"] == "notification_answer", paste
            if comment:
                assert _field(_answer_block(paste), "comments") == f"1, read them with: agent-orch asset comments {aid(qid)}"
            else:
                assert "comments=" not in paste
        assert len((await listed(assets, "q-approve", seat(ASKER)))["comments"]) == 1


# -- frames, lists, restart --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_changes_send_the_new_frame_and_bindings_never_list_as_assets(tmp_path):
    async with wired(tmp_path) as env:
        assets, frames = env[6], env[7]
        await ask(env, "q-frame")
        frames.clear()
        added = (await pin(assets, "q-frame", "One"))["comment"]
        await call(assets, "asset.comment.edit", "q-frame", comment_id=added["comment_id"], body="Two")
        await call(assets, "asset.comment.resolve", "q-frame", comment_id=added["comment_id"])
        await call(assets, "asset.comment.delete", "q-frame", comment_id=added["comment_id"])
        assert frames == [{"type": "design_review.update", "asset_id": aid("q-frame"), "question_id": "q-frame"}] * 4
        listing = await assets.asset({"type": "asset.list", "request_id": "l", "stream_id": ASKER,
                                      "_auth_context": OPERATOR})
        assert listing["type"] == "asset.list.ok" and listing["assets"] == [], listing


@pytest.mark.asyncio
async def test_a_restart_keeps_bindings_numbers_and_comments(tmp_path):
    path = tmp_path / "assets.db"
    async with wired(tmp_path, path=path) as env:
        notify, assets = env[0], env[6]
        await ask(env, "q-restart")
        await pin(assets, "q-restart", "Kept")
        await assets.stop()
        again = Assets(str(path), sessions=env[4])
        await again.start()
        notify.report_assets, again.notify = again, notify
        try:
            listing = await listed(again, "q-restart")
            assert [c["body"] for c in listing["comments"]] == ["Kept"]
            assert (await pin(again, "q-restart", "Next"))["comment"]["block_id"] == "pin-2"
        finally:
            await again.stop()
