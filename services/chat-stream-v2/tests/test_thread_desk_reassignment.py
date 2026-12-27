"""An ordinary Plus lead may change while its original seat is still open."""
import pytest

import test_send_semantics
from sessions import VerbError
from store import Store
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_lane_filing import request
from test_thread_plus_manual import Pane, seat
from test_thread_record import rpc
from test_thread_registry import command
from test_thread_spawn import (SPAWN, SpawnCtl, _native_machine, choice, clients, enable,
                               install_transcript, native_event, operator, prepare)

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


@pytest.mark.parametrize("case", ["lane_001", "lane_002", "lane_003", "lane_004", "lane_005",
                                  "fact_001", "fact_002"])
def test_desk_reassignment(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "rights.db")))

    async def journey(h):
        ledger, filing = await prepare(h)
        h.composite.thread_ledger = ledger
        monkeypatch.setattr(h.server, "spawnctl", SpawnCtl(h.store, h.sessions, tmux=Pane(),
                                                         machine=_native_machine(tmp_path)))

        def seed(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_composite_lanes
                    (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
                    VALUES ('wl-rights',?,'execution','Fixture lane','active','2026-01-01','2026-01-01')""",
                             (ledger.composite_stream,))

        await h.store.submit(seed)
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            await enable(h)
            await client.rpc("thread_ledger.setting.set", name="thread.evolution.writes", value="off")
            opened = await client.rpc(SPAWN, request_id="replacement-" + case, **choice())
            tid, chat = opened["thread_id"], opened["chat"]
            sid = chat["stream_id"]
            desk, lead = seat(h, SEAT_A), seat(h, SEAT_B)
            update_first = case in {"fact_001", "fact_002"}
            if update_first:
                install_transcript(h, monkeypatch)
                sent = await client.rpc("send", to_stream_id=sid, request_id="first",
                                        optimistic_id="first", text="Review this proposal.")
                assert sent["submission_confirmed"]
                await native_event(h, sid, "Reviewed.", "assistant", "response")
                await filing.tick()
            await command(h, "lead.set", tid, caller=desk, stream=SEAT_B)
            row = await rpc(h, "thread.show", lead, thread_id=tid, include_context=True)
            assert row["lead_qualifies"] and row["lead"]["stream_id"] == SEAT_B
            with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                await rpc(h, "thread.finish", lead, thread_id=tid)
            if update_first:
                source = dict(subject_kind="direct_message", subject_stream=sid, subject_id="first")
                changes = [dict(kind="objective", text="Review this proposal.", source=source)]
                with pytest.raises(VerbError, match="thread_ledger_unauthorized"):
                    await rpc(h, "thread.update", desk, thread_id=tid, key="desk", changes=changes)
                result = await rpc(h, "thread.update", lead, thread_id=tid, key="lead", changes=changes)
                assert result["changed"] == 1
            filed = await rpc(h, "thread.file", lead, **request(tid, "wl-rights", row["filing"]["sequence"]))
            assert filed["home_lane"] == "wl-rights"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.asyncio
async def test_original_lead_and_named_desk_finish_control(tmp_path):
    from test_thread_rolling import FINISH, answered, auth, live, reviewed, settle, show, updates
    from test_thread_status_enforcement import desk_input

    async with live(tmp_path, preview=False) as h:
        ruling = "fixture-review-consent"
        await desk_input(h, ruling, "Yes. Send a summary and update the lane.")
        await answered(h)
        with pytest.raises(ValueError, match="thread_ledger_unauthorized"):
            await command(h, "finish", h.thread, caller=auth(h.source))
        result = await reviewed(h, h.desk, review=dict(FINISH, ruling_message_id=ruling))
        assert result["outcome"] == "closed" and (await show(h))["state"] == "finished"
        await settle()
        assert len(h.phones.sent) == 1
        assert len([r for r in await updates(h) if r["kind"] == "milestone"]) == 1
