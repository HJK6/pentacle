"""The isolated Web gate's Plus journey fixture holds what a reconnecting client must render."""
from pathlib import Path

import pytest

from test_advisor_rule_forward import operator
from test_assistant_composite_addressing import _run
from test_thread_direct import prepare
from test_thread_record import enable
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def test_plus_journey_names_files_and_keeps_its_first_exchange_across_reconnect(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "test/e2e/lib"))
    from plus_journey_fixture import PlusJourney

    async def journey(h):
        await prepare(h)
        await enable(h)
        state = await PlusJourney(h.server, h.ledger, tmp_path).run()
        async with clients(h, tmp_path) as ((_, desktop), (_, phone)):
            for device in (phone, desktop):
                # Each connection is a fresh client, as after a Web or phone reconnect.
                async with operator(h, device) as client:
                    listed = [s["stream_id"] for s in (await client.rpc("list_sessions"))["active"]]
                    assert listed.count(state["stream"]) == 1
                    shown = await client.rpc("thread_ledger.thread.show", thread_id=state["thread"], include_context=True)
                    assert shown["title"] == state["title"] and shown["filing"]["home_lane"] == state["lane"], shown
                    events = (await client.rpc("request_stream_events", stream_id=state["stream"]))["events"]
                    assert [e["text"] for e in events if e["kind"] == "USER"] == state["user"]
                    assert [e["text"] for e in events if e["kind"] == "ASSIST_TEXT"] == state["assistant"]
                    control = await client.rpc("thread_ledger.thread.show", thread_id=state["control"]["thread"],
                                               include_context=True)
                    # The negative control fails every Plus expectation.
                    assert control["title"] == state["control"]["title"] != state["title"]
                    assert control["filing"]["home_lane"] is None
                    assert not (await client.rpc("request_stream_events", stream_id=state["control"]["stream"]))["events"]
        assert h.inputs_at(state["stream"]) == 0

    _run(tmp_path, journey, front_desk=True)
