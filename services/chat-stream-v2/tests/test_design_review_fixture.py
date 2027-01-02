"""The shared design comments fixture: real replies from the real handlers, for Web and phone tests.

`tests/fixtures/design_comments_v1.json` is what both clients test against. This test replays the
journey through a wired daemon and checks every reply equals the fixture, with only the clock
values replaced by stable placeholders. After a reviewed change,
`python tests/test_design_review_fixture.py --regenerate` rewrites it from the tree.
"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "design_comments_v1.json"
QID = "q-fixture-design"
NOTE = ("Real replies from the daemon's design review comment verbs (spec_pentacle__design_review_anchored_comments"
        "_2026_12), recorded by tests/test_design_review_fixture.py. Times are placeholders. Requests omit the "
        "connection's auth, named in `auth` instead: operator is a phone or Web operator connection, seat a "
        "verified agent seat token.")
_TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)$")


def _placeholders(value, seen):
    if isinstance(value, dict):
        return {k: _placeholders(v, seen) for k, v in value.items()}
    if isinstance(value, list):
        return [_placeholders(v, seen) for v in value]
    if isinstance(value, str) and _TIME.match(value):
        seen.setdefault(value, f"2026-12-23T10:00:{len(seen):02d}.000000Z")
        return seen[value]
    return value


async def record(tmp_path) -> dict:
    from test_design_review_comments import ASKER, STRANGER, OPERATOR, aid, ask, seat, wired

    steps: list[dict] = []
    async with wired(tmp_path) as env:
        notify, assets, frames = env[0], env[6], env[7]

        async def step(name, request, auth="operator", qid=QID):
            message = {**request, "request_id": name, "asset_id": request.get("asset_id", aid(qid))}
            context = OPERATOR if auth == "operator" else seat(STRANGER if auth == "other seat" else ASKER)
            reply = await assets.asset({**message, "_auth_context": context})
            steps.append({"name": name, "auth": auth, "request": message, "reply": reply})
            return reply

        def anchor(view, x, y):
            return {"v": 1, "view_id": view, "x": x, "y": y}

        asked = await ask(env, QID)
        await step("list-empty", {"type": "asset.comments.list"})
        frames.clear()
        await step("add-pin", {"type": "asset.comment.add", "block_id": "new", "anchor": anchor("overview", 0.62, 0.18),
                               "body": "Let me switch weeks here.", "client_ref": "web-1"})
        update = frames[0]
        await step("add-pin-retry", {"type": "asset.comment.add", "block_id": "new",
                                     "anchor": anchor("overview", 0.62, 0.18),
                                     "body": "Let me switch weeks here.", "client_ref": "web-1"})
        await step("add-to-pin", {"type": "asset.comment.add", "block_id": "pin-1", "body": "Keep the label short.",
                                  "client_ref": "web-2"})
        await step("add-pin-second", {"type": "asset.comment.add", "block_id": "new",
                                      "anchor": anchor("overview", 0.25, 0.7), "body": "Show the split by project.",
                                      "client_ref": "web-3"})
        await step("add-pin-other-screen", {"type": "asset.comment.add", "block_id": "new",
                                            "anchor": anchor("detail", 0.5, 0.5), "body": "Only for this project.",
                                            "client_ref": "phone-1"})
        await step("add-whole", {"type": "asset.comment.add", "section_id": "design", "block_id": "whole",
                                 "body": "Keep this layout.", "client_ref": "web-4"})
        edited = await step("edit", {"type": "asset.comment.edit", "comment_id": steps[3]["reply"]["comment"]["comment_id"],
                                     "body": "Keep the label to one word."})
        removed = await step("add-to-delete", {"type": "asset.comment.add", "block_id": "new",
                                               "anchor": anchor("detail", 0.1, 0.1), "body": "Never mind.",
                                               "client_ref": "web-5"})
        await step("delete-last-of-pin", {"type": "asset.comment.delete",
                                          "comment_id": removed["comment"]["comment_id"]})
        # A retry under a client_ref already used replays the first comment exactly as first added, whatever the
        # retry's text, and even after that comment was deleted: nothing is inserted, the list stays the truth.
        await step("retry-after-delete", {"type": "asset.comment.add", "block_id": "new",
                                          "anchor": anchor("detail", 0.1, 0.1), "body": "Never mind.",
                                          "client_ref": "web-5"})
        await step("retry-with-other-text", {"type": "asset.comment.add", "block_id": "new",
                                             "anchor": anchor("overview", 0.62, 0.18),
                                             "body": "Let me switch months here.", "client_ref": "web-1"})
        await step("list", {"type": "asset.comments.list"})
        await step("list-as-asker", {"type": "asset.comments.list"}, auth="seat")
        await step("resolve-as-asker", {"type": "asset.comment.resolve", "comment_id": edited["comment"]["comment_id"],
                                        "note": "Shortened"}, auth="seat")
        for name, request in (
            ("refuse-anchor-invalid", {"type": "asset.comment.add", "block_id": "new", "body": "x",
                                       "anchor": {**anchor("overview", 1.5, 0.2)}}),
            ("refuse-anchor-unknown-key", {"type": "asset.comment.add", "block_id": "new", "body": "x",
                                           "anchor": {**anchor("overview", 0.5, 0.2), "label": "Date"}}),
            # A JSON integer far past any float: refused by name, never an overflow.
            ("refuse-anchor-huge-integer", {"type": "asset.comment.add", "block_id": "new", "body": "x",
                                            "anchor": {**anchor("overview", 0.5, 0.2), "x": 10 ** 400}}),
            ("refuse-anchor-on-append", {"type": "asset.comment.add", "block_id": "pin-1", "body": "x",
                                         "anchor": anchor("overview", 0.5, 0.2)}),
            ("refuse-view-unknown", {"type": "asset.comment.add", "block_id": "new", "body": "x",
                                     "anchor": anchor("settings", 0.5, 0.2)}),
            ("refuse-pin-gone", {"type": "asset.comment.add", "block_id": "pin-4", "body": "x"}),
            ("refuse-reserved-publish", {"type": "asset.publish", "stream_id": ASKER, "title": "x",
                                         "content_type": "report", "body": "{}"}),
            ("refuse-reserved-delete", {"type": "asset.delete", "stream_id": ASKER}),
        ):
            await step(name, request)
        await step("refuse-operator-only", {"type": "asset.comment.add", "block_id": "pin-1", "body": "x"},
                   auth="seat")
        await step("refuse-unrelated-seat", {"type": "asset.comments.list"}, auth="other seat")
        await step("refuse-unavailable", {"type": "asset.comments.list"}, qid="q-fixture-none")
        await step("refuse-anchor-not-supported", {"type": "asset.comment.add", "asset_id": "fixture-report",
                                                   "stream_id": ASKER, "section_id": "s1", "block_id": "b1",
                                                   "body": "x", "anchor": anchor("overview", 0.5, 0.5)})
        await ask(env, "q-fixture-full")
        with sqlite3.connect(tmp_path / "assets.db") as conn:
            conn.execute("UPDATE design_review_bindings SET pins=999 WHERE question_id='q-fixture-full'")
        await step("refuse-pins-full", {"type": "asset.comment.add", "block_id": "new", "body": "x",
                                        "anchor": anchor("overview", 0.5, 0.5)}, qid="q-fixture-full")
        nid = asked["question"]["notification_id"]
        answered = await notify.notification({"type": "notification.resolve", "request_id": "answer",
                                              "notification_id": nid, "_auth_context": OPERATOR,
                                              "action_kind": "resolved", "custom_text": "4 comments",
                                              "submit": True})
        await step("refuse-closed", {"type": "asset.comment.add", "block_id": "pin-1", "body": "x"})
        await step("list-after-answer", {"type": "asset.comments.list"}, auth="seat")
    seen: dict[str, str] = {}
    return _placeholders({
        "schema": "design_comments_v1", "note": NOTE, "question_id": QID, "asset_id": aid(QID),
        "revision_id": asked["question"]["envelope"]["card"]["design"]["revision_id"],
        "screens": [{k: s[k] for k in ("view_id", "title", "w", "h")}
                    for s in asked["question"]["envelope"]["card"]["design"]["screens"]],
        "ask_reply_comments_asset_id": asked["comments_asset_id"],
        "update_frame": update,
        "answer_sent": {"custom_text": "4 comments"},
        "answer_recorded": {"custom_text": answered["notification"]["question"]["answer"]["custom_text"]},
        "steps": steps,
    }, seen)


def regenerate(tmp_path) -> dict:
    return asyncio.run(record(tmp_path))


@pytest.fixture(autouse=True)
def _isolated_design_library(tmp_path, monkeypatch):
    monkeypatch.setenv("PENTACLE_DESIGN_LIBRARY_ROOT", str(tmp_path / "no-library"))


@pytest.mark.asyncio
async def test_the_shared_fixture_is_what_the_daemon_replies(tmp_path):
    current = await record(tmp_path)
    pinned = json.loads(FIXTURE.read_text())
    assert [s["name"] for s in current["steps"]] == [s["name"] for s in pinned["steps"]]
    for now, then in zip(current["steps"], pinned["steps"]):
        assert now == then, now["name"]
    assert current == pinned


def test_the_fixture_names_every_refusal_and_the_proof_object():
    pinned = json.loads(FIXTURE.read_text())
    codes = {s["reply"].get("error_code") for s in pinned["steps"]} - {None}
    assert codes == {"design_anchor_invalid", "design_view_unknown", "design_pin_gone", "design_pins_full",
                     "design_review_closed", "design_review_operator_only", "design_review_unavailable",
                     "asset_id_reserved", "anchor_not_supported", "asset_unauthorized"}
    lists = [s["reply"] for s in pinned["steps"] if s["reply"]["type"] == "asset.comments.list.ok"]
    assert all(r["design_review"]["schema_version"] == 1 for r in lists)
    assert pinned["update_frame"] == {"type": "design_review.update", "asset_id": pinned["asset_id"],
                                      "question_id": pinned["question_id"]}
    assert pinned["answer_recorded"] == {"custom_text": "5 comments"}
    named = {s["name"]: s for s in pinned["steps"]}
    deleted = named["add-to-delete"]["reply"]["comment"]
    assert named["retry-after-delete"]["reply"] == {**named["add-to-delete"]["reply"], "request_id": "retry-after-delete"}
    assert deleted["comment_id"] not in [c["comment_id"] for c in named["list"]["reply"]["comments"]]
    assert named["retry-with-other-text"]["reply"]["comment"] == named["add-pin"]["reply"]["comment"]


if __name__ == "__main__" and sys.argv[1:] == ["--regenerate"]:
    import tempfile
    sys.path.insert(0, str(Path(__file__).parent))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    with tempfile.TemporaryDirectory() as tmp:
        import os
        os.environ["PENTACLE_DESIGN_LIBRARY_ROOT"] = str(Path(tmp) / "no-library")
        FIXTURE.write_text(json.dumps(regenerate(Path(tmp)), indent=1) + "\n")
