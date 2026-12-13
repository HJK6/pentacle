"""Timeline continuation by the four-field key loses nothing at tied timestamps."""

import json

import pytest

import thread_tags as tags
from test_assistant_composite_addressing import SENDER, _run
from test_thread_brief import OPERATOR
from test_thread_peer_ingress import setup_filing
from test_thread_request import _switch_on

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")

TIED = "2026-12-13T05:00:00.000000Z"
EARLIER = "2026-12-13T04:00:00.000000Z"


async def _file(ledger, h, monkeypatch, identities, stamp=TIED):
    with monkeypatch.context() as patch:
        patch.setattr(tags, "timestamp", lambda *args: stamp)
        for identity in identities:
            await ledger.request("request", {"words": "Paging need " + identity, "request_id": identity}, h.peer())


async def _pages(ledger, limit=2, **first):
    seen, key = [], None
    for _ in range(10):
        args = {"stream": SENDER, "kind": "request", "limit": limit} | first
        if key is not None:
            args["after_key"] = key
        page = await ledger.request("timeline", args, OPERATOR)
        if not page["entries"]:
            assert page["next_key"] is None
            return seen
        seen.extend(row["subject_id"] for row in page["entries"])
        last = page["entries"][-1]
        assert page["next_key"] == [last["happened_at"], last["subject_id"], last["subject_kind"],
                                    last["subject_stream"]]
        key = page["next_key"]
    raise AssertionError("paging did not end")


def _check(tmp_path, monkeypatch, order, check):
    async def body(h):
        ledger, _ = await setup_filing(h)
        await _switch_on(ledger)
        await _file(ledger, h, monkeypatch, ["page-old"], stamp=EARLIER)
        await _file(ledger, h, monkeypatch, order)
        await check(ledger)

    _run(tmp_path, body, front_desk=True)


def test_after_key_returns_every_entry_across_ties(tmp_path, monkeypatch):
    async def check(ledger):
        assert await _pages(ledger) == ["page-a", "page-b", "page-c", "page-old"]
        assert await _pages(ledger, limit=1) == ["page-a", "page-b", "page-c", "page-old"]

    _check(tmp_path, monkeypatch, ["page-a", "page-b", "page-c"], check)


def test_reverse_insertion_order(tmp_path, monkeypatch):
    async def check(ledger):
        assert await _pages(ledger) == ["page-a", "page-b", "page-c", "page-old"]

    _check(tmp_path, monkeypatch, ["page-c", "page-b", "page-a"], check)


def test_after_key_stable_across_rebuild(tmp_path, monkeypatch):
    async def check(ledger):
        first = await ledger.request("timeline", {"stream": SENDER, "kind": "request", "limit": 2}, OPERATOR)
        await ledger.request("rebuild", {}, OPERATOR)
        rest = await ledger.request("timeline", {"stream": SENDER, "kind": "request", "limit": 5,
                                                 "after_key": first["next_key"]}, OPERATOR)
        assert first["text"].endswith("next: --after-key '" + json.dumps(first["next_key"]) + "'")
        assert [row["subject_id"] for row in first["entries"] + rest["entries"]] == [
            "page-a", "page-b", "page-c", "page-old"]
        assert await _pages(ledger) == ["page-a", "page-b", "page-c", "page-old"]

    _check(tmp_path, monkeypatch, ["page-b", "page-c", "page-a"], check)


def test_timestamp_before_keeps_strictly_earlier(tmp_path, monkeypatch):
    async def check(ledger):
        page = await ledger.request("timeline", {"stream": SENDER, "kind": "request", "before": TIED}, OPERATOR)
        assert [row["subject_id"] for row in page["entries"]] == ["page-old"]
        for bad in ("2026-12-13", ["x"], [TIED, "a", "request", 1], [TIED, "a", "request"]):
            with pytest.raises(ValueError, match="thread_after_key_invalid|thread_time_invalid"):
                await ledger.request("timeline", {"stream": SENDER, "after_key": bad}, OPERATOR)

    _check(tmp_path, monkeypatch, ["page-a", "page-b", "page-c"], check)


def test_main_announces_after_the_sink_and_watches_every_task_before_waiting():
    from pathlib import Path
    source = (Path(__file__).parent.parent / "main.py").read_text()
    sink = source.index("await server.configure_error_alerts(outbound, alerts)")
    announce = source.index("announce_initialize(alerts, boot_id=lifecycle.instance_id)")
    first_task = source.index("tasks: list[asyncio.Task] = [")
    watch = source.index("task_watch.watch(tasks)")
    stop = source.index("    await stop\n")
    assert sink < announce < first_task < source.rindex("tasks.append(", 0, watch) < watch < stop
    assert source.index("task_watch.stop()") > stop
