"""A continuation key identifies the last returned row, even on a final page."""
import json

import pytest

import test_send_semantics
import thread_home
import thread_tags
from store import Store
from test_advisor_rule_forward import input_row, operator
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, _run
from test_assistant_home_protection import _landed, seat
from test_thread_cutover import cutoff
from test_thread_direct import prepare
from test_thread_publish_tags import run
from test_thread_record import enable, rpc
from test_thread_registry import command, configure, opened, tag
from test_thread_start import clients


def _keys(page):
    keys = [[row[name] for name in ("happened_at", "subject_id", "subject_kind", "subject_stream")]
            for row in page["entries"]]
    assert page["next_key"] == (keys[-1] if keys else None)
    return keys


@pytest.fixture
def tied_pages(tmp_path, monkeypatch):
    pages = {}

    async def body(h):
        await configure(h)
        # Force the continuation to use the subject key within a single timestamp.
        timestamp = thread_tags.timestamp
        stamp = timestamp()
        monkeypatch.setattr(thread_tags, "timestamp", lambda value=None: timestamp(value) if value else stamp)
        thread = await opened(h, "Original")
        await command(h, "rename", thread, title="Revised")
        await command(h, "park", thread)

        async def read(limit, **args):
            page = await rpc(h, "timeline", thread=thread, limit=limit, **args)
            assert page["type"] == "thread_ledger.timeline.ok", page
            return page

        pages["short"] = await read(4)
        pages["exact"] = await read(3)
        pages["one_over"] = await read(2)
        pages["continuation"] = await read(2, after_key=pages["one_over"]["next_key"])
        pages["exhausted"] = await read(2, after_key=pages["continuation"]["next_key"])

    run(tmp_path, body)
    return pages


def test_timeline_cursor_control(tied_pages):
    rows = tied_pages["short"]["entries"]
    assert [row["detail"] for row in rows] == ["opened", "renamed", "parked"]
    assert len({row["happened_at"] for row in rows}) == 1
    keys = _keys(tied_pages["short"])
    assert _keys(tied_pages["exact"]) == keys
    assert _keys(tied_pages["one_over"]) == keys[:2]
    assert _keys(tied_pages["continuation"]) == keys[2:]
    assert _keys(tied_pages["exhausted"]) == []


@pytest.mark.parametrize("case,expected", [
    ("short", False),
    ("exact", False),
    ("one_over", True),
    ("continuation", False),
    ("exhausted", False),
])
def test_timeline_has_more(tied_pages, case, expected):
    page = tied_pages[case]
    assert page.get("has_more") is expected


def test_timeline_kind_excludes_older_event(tmp_path, monkeypatch):
    async def body(h):
        await configure(h)
        with monkeypatch.context() as clock:
            timestamp = thread_tags.timestamp
            clock.setattr(thread_tags, "timestamp", lambda value=None: timestamp(value) if value else
                          "2000-01-01T00:00:00.000000Z")
            thread = await opened(h, "Filtered history")
        await h.route("question")
        await tag(h, "question", thread)
        both = await rpc(h, "timeline", thread=thread, limit=2)
        assert [row["entry_kind"] for row in both["entries"]] == ["operator_message", "thread_event"]
        page = await rpc(h, "timeline", thread=thread, kind="operator_message", limit=1)
        assert _keys(page) == _keys(both)[:1]
        assert page.get("has_more") is False

    run(tmp_path, body)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_earlier_home_history_has_more(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "earlier-home.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        await h.store.put(thread_tags.ENFORCE, "off")  # Exchange from before classification.
        h.composite.dispatch = _landed
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as peer:
            # Finish one Home exchange before protecting the new owner's stream.
            common = {"stream_id": COMPOSITE_CHAT, "thread_home_v2": True}
            await peer.rpc("send", **common, msg_id="earlier", message="Earlier exchange")
            await h.composite._run_worker()
            route = await input_row(h, "earlier")
            alias = json.loads(route["route_json"])["home_thread_id"]
            dispatch = route["dispatch_id"]
            async with seat(h, SEAT_A) as desk:
                final = await desk("assistant.publish", request_id="publish:" + dispatch,
                                   composite_stream_id=COMPOSITE_CHAT, dispatch_id=dispatch,
                                   reply_to_message_id="earlier", publish_kind="prose",
                                   response_state="final", message="Earlier reply", owes="none")
                assert final.get("event_id"), final
            current = await peer.rpc("thread_ledger.thread.show", thread_id=alias)
            finished = await peer.rpc("thread_ledger.thread.finish", thread_id=alias,
                                      expected_revision=current["revision"], reason="Example exchange complete",
                                      evidence="publication:publish:" + dispatch)
            assert finished.get("state") == "finished", finished
            latest = await peer.rpc("send", **common, msg_id="latest", message="Current exchange")
            assert latest["receipt_id"]
            owner = await input_row(h, "latest")
            assert json.loads(owner["route_json"])["home_thread_id"] != alias
            enabled = await peer.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="on")
            assert enabled["value"] == "on"
            await rpc(h, "setting.set", name=thread_tags.SHARED_HOME_HISTORY, value="on")

            async def history(limit, **args):
                page = await peer.rpc("thread_ledger." + thread_home.HISTORY, thread_id=alias, limit=limit, **args)
                assert page.get("source_thread_id") == alias, page
                return page

            # Include lifecycle events in the count without hard-coding their number.
            short = await history(50)
            keys = _keys(short)
            assert 1 < len(keys) < 50
            assert [key[1] for key in keys if key[2] == "operator_message"] == ["earlier"]
            exact = await history(len(keys))
            first = await history(len(keys) - 1)
            last = await history(1, after_key=first["next_key"])
            empty = await history(1, after_key=last["next_key"])
            assert _keys(exact) == keys
            assert _keys(first) == keys[:-1]
            assert _keys(last) == keys[-1:]
            assert _keys(empty) == []
            assert first.get("has_more") is True
            for page in (short, exact, last, empty):
                assert page.get("has_more") is False

    _run(tmp_path, journey, front_desk=True)
