"""Links to catalog boards on the caller's own chat: the board table, text-only links and refusals."""
import hashlib
import re
from pathlib import Path

import pytest

from _shared.asset_schema import NEXT_WEB_HOST_ACTIONS
from design_links import linkable_board, validate_catalog_link
from sessions import VerbError
from test_send_image import FakeBlobStore, FakeTmux, PNG, SHA, STREAM, _att, _new_comms, _open, _run, _server
from test_send_design_link import LINK as DESIGN_LINK

ROOT = Path(__file__).resolve().parents[3]
JPEG = b"\xff\xd8\xff\xe0fixture-jpeg"
JPEG_SHA = hashlib.sha256(JPEG).hexdigest()
WEB = {"script": "web/fixture.js", "sha256": "b" * 64}

# Made-up boards covering every row of the table in docs/chat_protocol.md.
BOARDS = [
    {"id": "fixture-hosted", "name": "Fixture hosted", "kind": "hosted-view", "hosted": {"url": "https://fixture.example.ts.net/"}},
    {"id": "fixture-adapter", "name": "Fixture adapter", "kind": "web-adapter", "web": WEB},
    {"id": "fixture-assets", "name": "Fixture assets", "kind": "web-adapter", "web": WEB, "actions": ["assetList", "assetGet"]},
    {"id": "fixture-household", "name": "Fixture household", "kind": "web-adapter", "web": WEB, "actions": ["assetGet", "household"]},
    {"id": "fixture-report", "name": "Fixture report", "kind": "report", "report": {}},
    {"id": "fixture-built-in", "name": "Fixture built-in", "kind": "built-in"},
    {"id": "fixture-hidden", "name": "Fixture hidden", "kind": "web-adapter", "web": WEB, "visible": False},
]


def _catalog(boards=BOARDS):
    async def read():
        return boards
    return read


def _send(change=None, *, boards=BOARDS, blobs=None, request_id="fixture-catalog"):
    comms, store, sessions = _new_comms(FakeTmux(), blob_store=blobs or FakeBlobStore({SHA: PNG, JPEG_SHA: JPEG}))
    server, frames = _server(comms, store, sessions)
    if boards is not None:
        server.dashboard_catalog = _catalog(boards)
    payload = {"type": "send_image", "request_id": request_id, "caption": "Dashboard: fixture-adapter",
               "attachments": [], "dashboard_link": {"dashboard": "fixture-adapter"},
               "_auth_context": {"token_verified": True, "stream_id": STREAM}, **(change or {})}

    async def run():
        try:
            await _open(sessions)
            first = await server._on_send_image(payload)
            retry = await server._on_send_image(payload)
            history = await store.fetch_session_event_tail(STREAM, limit=20)
            return first, retry, [f["event"] for f in frames if f.get("type") == "chat.event"], history
        finally:
            store.stop()

    return _run(run())


@pytest.mark.parametrize("change, link, attachments", [
    ({}, {"dashboard": "fixture-adapter"}, []),
    ({"dashboard_link": {"dashboard": "fixture-hosted"}, "caption": "Dashboard: fixture-hosted"},
     {"dashboard": "fixture-hosted"}, []),
    ({"dashboard_link": {"dashboard": "fixture-adapter", "target": {"path": ["a", "b", "c"]}, "title": " Item "},
      "caption": "Item"}, {"dashboard": "fixture-adapter", "target": {"path": ["a", "b", "c"]}, "title": "Item"}, []),
    ({"dashboard_link": {"dashboard": "fixture-assets", "subtitle": "Shelf"}, "attachments": [_att()]},
     {"dashboard": "fixture-assets", "subtitle": "Shelf"}, [_att()]),
])
def test_catalog_link_is_stored_once_with_text_and_optional_png(change, link, attachments):
    first, retry, events, history = _send(change)
    assert first["duplicate"] is False and retry["duplicate"] is True
    event, = events
    assert event["raw"]["dashboard_link"] == link
    assert event["text"] and event["attachments"] == attachments
    assert event["content_kind"] == ("image_and_text" if attachments else "text")
    stored, = [item for item in history if item.get("raw", {}).get("dashboard_link")]
    assert stored["raw"]["dashboard_link"] == link and stored["attachments"] == attachments


@pytest.mark.parametrize("change, boards", [
    ({"dashboard_link": {"dashboard": "fixture-missing"}}, BOARDS),
    ({"dashboard_link": {"dashboard": "fixture-hidden"}}, BOARDS),
    ({"dashboard_link": {"dashboard": "fixture-report"}}, BOARDS),
    ({"dashboard_link": {"dashboard": "fixture-built-in"}}, BOARDS),
    ({"dashboard_link": {"dashboard": "fixture-household"}}, BOARDS),
    ({"dashboard_link": {"dashboard": "fixture-hosted", "target": {"path": ["a"]}}}, BOARDS),
    ({"dashboard_link": {"dashboard": "fixture-adapter", "target": {"path": ["a", "b", "c", "d"]}}}, BOARDS),
    ({"dashboard_link": {"dashboard": "fixture-adapter", "target": {"path": ["Bad"]}}}, BOARDS),
    ({"dashboard_link": {"dashboard": "fixture-adapter", "target": {"path": []}}}, BOARDS),
    ({"dashboard_link": {"dashboard": "fixture-adapter", "target": {"path": ["a"], "view": "b"}}}, BOARDS),
    ({"dashboard_link": {"dashboard": "fixture-adapter", "revision_id": "a" * 64}}, BOARDS),
    ({"dashboard_link": {"dashboard": "fixture-adapter", "title": " "}}, BOARDS),
    ({"dashboard_link": {"dashboard": "Fixture"}}, BOARDS),
    ({"attachments": [_att(), _att()]}, BOARDS),
    ({"attachments": [_att("image/jpeg", JPEG_SHA)]}, BOARDS),
    ({"attachments": [_att("image/png", JPEG_SHA)]}, BOARDS),
    ({"caption": "  "}, BOARDS),
    ({}, None),
])
def test_catalog_link_refusals_store_nothing(change, boards):
    comms, store, sessions = _new_comms(FakeTmux(), blob_store=FakeBlobStore({SHA: PNG, JPEG_SHA: JPEG}))
    server, frames = _server(comms, store, sessions)
    if boards is not None:
        server.dashboard_catalog = _catalog(boards)

    async def run():
        try:
            await _open(sessions)
            with pytest.raises(VerbError) as exc:
                await server._on_send_image({
                    "request_id": "fixture-refusal", "caption": "Dashboard: fixture-adapter", "attachments": [],
                    "dashboard_link": {"dashboard": "fixture-adapter"},
                    "_auth_context": {"token_verified": True, "stream_id": STREAM}, **change,
                })
            assert exc.value.code == "dashboard_link_invalid"
            assert not [f for f in frames if f.get("type") == "chat.event"]
            assert not [e for e in await store.fetch_session_event_tail(STREAM, limit=20) if e.get("raw", {}).get("dashboard_link")]
        finally:
            store.stop()

    _run(run())


@pytest.mark.parametrize("attachments", [{}, False, 0, "", "fixture"])
def test_only_an_absent_or_empty_upload_list_is_a_bare_link(attachments):
    comms, store, sessions = _new_comms(FakeTmux(), blob_store=FakeBlobStore({SHA: PNG}))
    server, frames = _server(comms, store, sessions)
    server.dashboard_catalog = _catalog()

    async def run():
        try:
            await _open(sessions)
            with pytest.raises(VerbError) as exc:
                await server._on_send_image({
                    "request_id": "fixture-malformed", "caption": "Dashboard: fixture-adapter", "attachments": attachments,
                    "dashboard_link": {"dashboard": "fixture-adapter"},
                    "_auth_context": {"token_verified": True, "stream_id": STREAM},
                })
            assert exc.value.code == "attachment_invalid", attachments
            assert not [f for f in frames if f.get("type") == "chat.event"]
        finally:
            store.stop()

    _run(run())


@pytest.mark.parametrize("change", [{}, {"attachments": None}])
def test_a_text_only_link_needs_no_blob_reader(change):
    comms, store, sessions = _new_comms(FakeTmux(), blob_store=FakeBlobStore({}))
    comms.blob_store = None
    server, frames = _server(comms, store, sessions)
    server.dashboard_catalog = _catalog()
    payload = {"request_id": "fixture-no-reader", "caption": "Dashboard: fixture-adapter",
               "dashboard_link": {"dashboard": "fixture-adapter"},
               "_auth_context": {"token_verified": True, "stream_id": STREAM}, **change}

    async def run():
        try:
            await _open(sessions)
            result = await server._on_send_image(payload)
            assert result["duplicate"] is False
            event, = [f["event"] for f in frames if f.get("type") == "chat.event"]
            assert event["raw"]["dashboard_link"] == {"dashboard": "fixture-adapter"} and event["attachments"] == []
            payload["attachments"] = [_att()]
            payload["request_id"] = "fixture-no-reader-picture"
            with pytest.raises(VerbError) as exc:
                await server._on_send_image(payload)
            assert exc.value.code == "attachment_fetch_failed", "an upload still needs the reader"
        finally:
            store.stop()

    _run(run())


def test_design_link_keeps_its_rules_with_a_catalog_present():
    comms, store, sessions = _new_comms(FakeTmux())
    server, frames = _server(comms, store, sessions)
    server.dashboard_catalog = _catalog([*BOARDS, {"id": "design", "name": "Shadow", "kind": "built-in"}])

    async def run():
        try:
            await _open(sessions)
            for change, code in [({"attachments": []}, "attachment_invalid"),
                                 ({"attachments": [_att("image/jpeg")]}, "dashboard_link_png_required"),
                                 ({"dashboard_link": {"dashboard": "design"}}, "dashboard_link_invalid")]:
                with pytest.raises(VerbError) as exc:
                    await server._on_send_image({"request_id": "fixture-design", "attachments": [_att()],
                        "dashboard_link": DESIGN_LINK,
                        "_auth_context": {"token_verified": True, "stream_id": STREAM}, **change})
                assert exc.value.code == code
            ok = await server._on_send_image({"request_id": "fixture-design", "attachments": [_att()],
                "dashboard_link": DESIGN_LINK, "_auth_context": {"token_verified": True, "stream_id": STREAM}})
            assert ok["type"] == "send_image.ok"
        finally:
            store.stop()

    _run(run())


def test_board_table():
    assert [board["id"] for board in BOARDS if linkable_board(board)] == ["fixture-hosted", "fixture-adapter", "fixture-assets"]
    with pytest.raises(VerbError):
        validate_catalog_link({"dashboard": "fixture-adapter"}, None)
    assert validate_catalog_link({"dashboard": "fixture-adapter"}, BOARDS) == {"dashboard": "fixture-adapter"}


def test_web_host_actions_match_web():
    source = (ROOT / "renderer/next/hosted_dashboards.js").read_text()
    match = re.search(r"const NEXT_ACTIONS = new Set\(\[([^\]]*)\]\)", source)
    assert match, "renderer/next/hosted_dashboards.js must declare NEXT_ACTIONS"
    assert set(re.findall(r"'([A-Za-z]+)'", match.group(1))) == NEXT_WEB_HOST_ACTIONS


def test_daemon_reads_boards_from_the_configured_catalog_only(tmp_path):
    import asyncio
    import json
    from unittest.mock import patch

    from assets import Assets
    from test_dashboard_catalog_assets import CATALOG_CASES, CATALOG_SPEC_ID, _publish

    catalog = CATALOG_CASES["valid"][0]["catalog"]

    async def main():
        class Seats:
            def get(self, sid):
                return {"host": "fixturehost", "status": "open", "role": "worker", "spec_ids": []}
        results = []
        for spec_id in (CATALOG_SPEC_ID, "example__other_catalog"):
            assets = Assets(str(tmp_path / f"{spec_id}.db"), sessions=Seats(), fleet_hosts={"fixturehost"},
                            catalog_spec_id=spec_id)
            await assets.start()
            try:
                empty = await assets.dashboard_boards()
                await _publish(assets, "fixturehost:seat1", "dashboard-catalog", content_type="dashboard-catalog",
                               body=json.dumps(catalog), spec_id=CATALOG_SPEC_ID)
                results.append((empty, await assets.dashboard_boards()))
            finally:
                await assets.stop()
        return results

    with patch.dict("os.environ", {"PENTACLE_HOSTED_DASHBOARD_TAILNET_SUFFIX": "example.ts.net",
                                   "PENTACLE_HOSTED_DASHBOARD_PENTACLE_ORIGIN": "https://pentacle.example.ts.net"}):
        (empty, boards), (_, other) = asyncio.run(main())
    assert empty is None and boards == catalog["boards"]
    assert other is None
