"""Fixed settings answer the same on every installation, whatever choice it stored before."""

import sqlite3
from contextlib import closing

import pytest

import thread_tags as tags
from assistant_composite import AssistantComposite, AssistantCompositeConfig
from test_advisor_rule_forward import operator
from test_assistant_composite_addressing import _run
from test_send_semantics import HOST
from test_thread_brief import OPERATOR
from test_thread_filing import insert_receipt
from test_thread_start import START, clients
from thread_ledger import ThreadLedger

KINDS, APPEND, FILING = tags.KINDS, tags.APPEND_V2, tags.FILING
FIXED = tags.DEFAULTS[KINDS], "on", "on"
LOCAL = HOST + ":assistant"


@pytest.mark.parametrize("stored", [
    pytest.param({}, id="fresh"),
    pytest.param({KINDS: "goal,lane"}, id="old-kinds"),
    pytest.param({KINDS: "idea,thread"}, id="custom"),
    pytest.param({KINDS: "idea", APPEND: "on", FILING: "on"}, id="explicit"),
    pytest.param({APPEND: "off"}, id="append-off"),
    pytest.param({FILING: "off"}, id="filing-off"),
    pytest.param({KINDS: "thread,,goal"}, id="invalid-kinds"),
    pytest.param({APPEND: "true"}, id="invalid-append"),
    pytest.param({FILING: b"on"}, id="invalid-filing"),
])
def test_read_defaults_without_writing(stored):
    """A stored row for a fixed key is ignored and stays for a rollback."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        db.executemany("INSERT INTO kv VALUES (?, ?)", stored.items())
        before = db.total_changes
        actual = tuple(tags.setting(db, key) for key in (KINDS, APPEND, FILING))
        assert db.total_changes == before and dict(db.execute("SELECT k,v FROM kv")) == stored
        for key in (tags.HOME_ROUTE, tags.PROTECTED_HOME, tags.START_REQUIRE, tags.ENFORCE, tags.LEAD_MODE):
            assert tags.setting(db, key) == "off"
        assert actual == FIXED, "effective settings"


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


def test_stored_kinds_without_thread_start_filing_once(tmp_path):
    async def journey(h):
        await h.store.put(KINDS, "goal,lane")
        ledger = h.server.thread_ledger
        await ledger.initialize()
        assert ledger.available, ledger.init_error
        assert ledger.composite_stream == h.composite.config.stream_id

        async def activation():
            return await h.store.read_feature(lambda c: c.execute(
                "SELECT happened_at FROM v2_thread_filing_state WHERE source='started'").fetchone())

        first = await activation()
        assert first and ledger.subscriber_timing, "startup did not activate filing"
        with pytest.raises(ValueError, match="thread_setting_retired"):
            await ledger.request("setting.set", {"name": KINDS, "value": "goal,lane"}, OPERATOR)
        await ledger.initialize()
        assert tuple(await activation()) == tuple(first)
        # An earlier release can still read the stored choice after a rollback.
        assert await h.store.get(KINDS) == "goal,lane"
        assert await h.store.get(FILING) is None and await h.store.get(APPEND) is None

    _run(tmp_path, journey)


ALWAYS = tags.STATUS_ENFORCEMENT, tags.CLOSE_NOTICE


def test_a_new_installation_counts_messages_and_sends_the_closing_line(tmp_path, monkeypatch):
    import thread_finish_notice
    import thread_status_enforcement as enforcement
    from test_assistant_composite_addressing import SEAT_A
    from test_thread_answer import seat
    from test_thread_direct import prepare

    sent = []
    monkeypatch.setattr(thread_finish_notice, "announce", lambda ledger, notice: sent.append(notice["text"]))

    async def journey(h):
        ledger, _ = await prepare(h)
        for name in ALWAYS:
            assert (await ledger.request("setting.get", {"name": name}, OPERATOR))["value"] == "on"
            assert await h.store.get(name) is None
        start = await h.store.read_feature(enforcement.activation)
        assert start and start["saved_at"]
        await ledger.initialize()
        assert await h.store.read_feature(enforcement.activation) == start
        identity = (await ledger.request("thread.open", {"title": "First"}, OPERATOR))["thread_id"]
        await ledger.request("thread.finish", {"thread_id": identity, "reason": "All settled"}, seat(h, SEAT_A))
        assert sent == ["Thread closed: All settled"]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("stored", ["off", "damaged"])
def test_a_saved_choice_stays_after_an_upgrade(tmp_path, stored):
    import thread_status_enforcement as enforcement

    async def journey(h):
        for name in ALWAYS:
            await h.store.put(name, stored)
        ledger = h.server.thread_ledger
        for _ in range(2):
            await ledger.initialize()
            assert ledger.available, ledger.init_error
            for name in ALWAYS:
                assert await h.store.get(name) == stored
                assert await h.store.read_feature(lambda conn: tags.setting(conn, name)) == "off"
            assert await h.store.read_feature(enforcement.cutoff) is None

    _run(tmp_path, journey, front_desk=True)
