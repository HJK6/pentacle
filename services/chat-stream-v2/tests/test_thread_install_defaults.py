"""Installation defaults must distinguish an absent setting from an operator's choice."""

import sqlite3
from contextlib import closing

import pytest

import thread_tags as tags
from assistant_composite import AssistantComposite, AssistantCompositeConfig
from test_advisor_rule_forward import operator
from test_assistant_composite_addressing import _run
from test_send_semantics import HOST
from test_thread_brief import OPERATOR
from test_thread_direct import prepare
from test_thread_filing import insert_receipt
from test_thread_spawn import SPAWN, choice
from test_thread_start import START, clients
from thread_ledger import ThreadLedger

KINDS, APPEND, FILING = tags.KINDS, tags.APPEND_V2, tags.FILING
DEFAULT_KINDS = "goal,lane,thread"
LOCAL = HOST + ":assistant"


@pytest.mark.parametrize(("stored", "expected"), [
    pytest.param({}, (DEFAULT_KINDS, "on", "on"), id="fresh"),
    pytest.param({KINDS: "goal,lane"}, ("goal,lane", "off", "off"), id="old-kinds"),
    pytest.param({KINDS: "idea,thread"}, ("idea,thread", "on", "on"), id="custom"),
    pytest.param({KINDS: "idea", APPEND: "on", FILING: "on"}, ("idea", "on", "on"), id="explicit"),
    pytest.param({APPEND: "off"}, (DEFAULT_KINDS, "off", "on"), id="append-off"),
    pytest.param({FILING: "off"}, (DEFAULT_KINDS, "on", "off"), id="filing-off"),
    pytest.param({KINDS: "thread,,goal"}, ("goal,lane", "off", "off"), id="invalid-kinds"),
    pytest.param({APPEND: "true"}, (DEFAULT_KINDS, "off", "on"), id="invalid-append"),
    pytest.param({FILING: b"on"}, (DEFAULT_KINDS, "on", "off"), id="invalid-filing"),
])
def test_read_defaults_without_writing(stored, expected):
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        db.executemany("INSERT INTO kv VALUES (?, ?)", stored.items())
        before = db.total_changes
        actual = tuple(tags.setting(db, key) for key in (KINDS, APPEND, FILING))
        assert db.total_changes == before and dict(db.execute("SELECT k,v FROM kv")) == stored
        for key in (tags.HOME_ROUTE, tags.PROTECTED_HOME, tags.START_REQUIRE, tags.ENFORCE, tags.LEAD_MODE):
            assert tags.setting(db, key) == "off"
        assert actual == expected, "effective settings"


@pytest.mark.parametrize("value", ["off", "broken"])
def test_no_picker_or_launch_without_filing(tmp_path, monkeypatch, value):
    async def journey(h):
        await prepare(h)
        await h.store.put(APPEND, "on")
        await h.store.put(FILING, value)
        calls = []

        async def launch(msg):
            calls.append(msg)
            raise AssertionError("provider launched without filing")

        monkeypatch.setattr(h.server, "_on_spawn", launch)
        async with clients(h, tmp_path) as (_, (_, phone)):
            async with operator(h, phone) as client:
                data = await client.rpc("thread_ledger.thread.list", overview=True, include_context=True)
                assert data.get("threads") == [], data
                assert "chat_spawn" not in data, "picker offered without filing"
                result = await client.rpc(SPAWN, request_id="no-filing", **choice())
                assert result.get("error_code") == "thread_spawn_unavailable", result
                assert not calls
                assert await h.store.get(FILING) == value

    _run(tmp_path, journey, front_desk=True)


def test_no_assistant_queue_for_local_parent(tmp_path):
    async def journey(h):
        h.server.assistant_composite = AssistantComposite(h.store, config=AssistantCompositeConfig.from_env({}))
        ledger = h.server.thread_ledger
        await ledger.initialize()
        assert ledger.available, ledger.init_error
        assert ledger.composite_stream == LOCAL, "missing local ledger parent"
        async with clients(h, tmp_path) as ((_, desktop), _):
            async with operator(h, desktop) as client:
                overview = await client.rpc("thread_ledger.thread.list", overview=True, include_context=True)
                assert overview.get("chat_spawn") and "start_protocol" not in overview, overview
                opened = await ledger.request("thread.open", {"title": "Local"}, OPERATOR)
                identity = opened["thread_id"]
                shown = await client.rpc("thread_ledger.thread.show", thread_id=identity,
                                         include_context=True, append_protocol="composite_v2")
                assert shown.get("title") == "Local", shown
                assert not any(shown.get(k) for k in ("append_protocol", "pending_protocol", "closed_protocol"))
                for action in (START, "thread_ledger.thread.append.v1", "thread_ledger.thread.append.v2"):
                    fields = {} if action == START else {"thread_id": identity}
                    denied = await client.rpc(action, request_id="no-route-" + action, input="Hello", **fields)
                    assert denied.get("error_code") == "thread_composite_unavailable", denied
                assert not await h.store.read_feature(lambda c: c.execute(
                    "SELECT 1 FROM v2_assistant_composite_routes LIMIT 1").fetchone())
                for key in (KINDS, APPEND, FILING):
                    assert await h.store.get(key) is None

    _run(tmp_path, journey)


def test_changed_host_cannot_adopt_local_threads(tmp_path):
    async def journey(h):
        h.server.assistant_composite = AssistantComposite(h.store, config=AssistantCompositeConfig.from_env({}))
        ledger = h.server.thread_ledger
        await ledger.initialize()
        assert ledger.composite_stream == LOCAL, "missing local ledger parent"
        thread = await ledger.request("thread.open", {"title": "Remember"}, OPERATOR)
        h.server.local_host = "different"
        changed = ThreadLedger(server=h.server)
        await changed.initialize()
        assert changed.available, changed.init_error
        with pytest.raises(ValueError, match="thread_composite_unavailable"):
            await changed.request("thread.list", {}, OPERATOR)
        assert await h.store.read_feature(lambda c: c.execute(
            "SELECT stream_id FROM v2_threads WHERE thread_id=?", (thread["thread_id"],)).fetchone()[0]) == LOCAL

    _run(tmp_path, journey)


def test_first_activation_excludes_existing_receipts(tmp_path):
    async def journey(h):
        def before(conn):
            with conn:
                insert_receipt(conn, 1, at=tags.timestamp())

        await h.store.submit(before)
        ledger = h.server.thread_ledger
        await ledger.initialize()
        assert ledger.available, ledger.init_error

        def boundary(conn):
            return dict(conn.execute("""SELECT source,position FROM v2_thread_filing_state
                WHERE source IN ('receipts','direct_input_started')"""))

        first = await h.store.read_feature(boundary)
        assert first == {"receipts": 1, "direct_input_started": 1}, "no preactivation receipts"
        assert await h.store.get(FILING) is None
        await ledger.initialize()
        assert await h.store.read_feature(boundary) == first

    _run(tmp_path, journey)


def test_kinds_change_starts_missing_filing_once(tmp_path):
    async def journey(h):
        await h.store.put(KINDS, "goal,lane")
        ledger = h.server.thread_ledger
        await ledger.initialize()
        assert ledger.available, ledger.init_error
        assert ledger.composite_stream == h.composite.config.stream_id

        async def activation():
            return await h.store.read_feature(lambda c: c.execute(
                "SELECT happened_at FROM v2_thread_filing_state WHERE source='started'").fetchone())

        assert await activation() is None
        await ledger.request("setting.set", {"name": KINDS, "value": DEFAULT_KINDS}, OPERATOR)
        first = await activation()
        assert first and ledger.subscriber_timing, "kinds did not activate filing"
        await ledger.request("setting.set", {"name": KINDS, "value": "goal,lane"}, OPERATOR)
        assert not ledger.subscriber_timing
        await ledger.request("setting.set", {"name": KINDS, "value": DEFAULT_KINDS}, OPERATOR)
        assert tuple(await activation()) == tuple(first)
        assert await h.store.get(FILING) is None and await h.store.get(APPEND) is None

    _run(tmp_path, journey)
