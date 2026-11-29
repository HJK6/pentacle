"""B16: an inert work scan or worked pass does not re-broadcast work_lanes.inventory; real changes still do."""
import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import work_lanes_projection
from _shared.usage_time import iso
from work_lane_worked import WorkedCache, worked_from_time
from work_lanes_projection import WorkLanesInventory
from test_work_lanes import run
from test_work_lane_goals import scanner, write_goal, write_item

LANES, MEMBERS, K = 20, 8, 10


def _metrics(seats=1):
    return {"elapsed_delivery_h": {"censored": False, "value_h": 2.0}, "activity_proxy_h": {"value": 1.0},
            "seats": seats, "qa_rounds": 1}


class Seats:
    def __init__(self, *rows):
        self.rows = list(rows)

    def list_open(self):
        return [dict(row) for row in self.rows]


async def _rig(env, root, monkeypatch):
    """Twenty source-membered lanes, one with a qualifying lead whose card has an ETA."""
    clock = [time.time()]
    monkeypatch.setattr(work_lanes_projection, "_iso_now", lambda: iso(clock[0]))
    lanes, items = [], []
    for i in range(LANES):
        lane = (await env.adopt(key=f"stream:clock-{i:02}", **({"state": "paused", "owner": "operator"} if i else {})))["lane"]
        write_goal(root, lane["lane_id"], name=f"g{i:02}")
        items += [write_item(root, f"l{i:02}m{j}", epic=f"epic_g{i:02}") for j in range(MEMBERS)]
        lanes.append(lane)
    lead = {"stream_id": lanes[0]["bound_stream_id"], "session_generation": lanes[0]["bound_generation"],
            "status": "open", "online": True, "status_card": {"goal": "Fixture", "eta_at": iso(clock[0] + 7200)}}
    frames, source, metrics, passed = [], scanner(root), {"seats": 1}, asyncio.Event()

    async def broadcast(frame):
        frames.append(frame)
    inv = WorkLanesInventory(env.store, Seats(lead), broadcast, refresh_min_s=0)
    inv.worked = WorkedCache(root, root, changed=passed.set, clock=lambda: clock[0], wall_clock=lambda: clock[0], initial_delay_s=0,
                             reader=lambda ids, _d, _w, now: {s: worked_from_time(_metrics(**metrics), iso(now)) for s in ids})
    rig = SimpleNamespace(env=env, root=root, clock=clock, lanes=lanes, items=items, frames=frames, inv=inv,
                          metrics=metrics)

    async def scan(advance=60):
        clock[0] += advance
        await env.store.reconcile_work_observations(source.scan_work_observations(now=clock[0]), settle_s=0, sweep=True)
        return await inv.emit_if_changed()

    async def worked(advance=1800):  # One TTL later on the cache clock seam.
        clock[0] += advance
        passed.clear()
        inv.worked.refresh(await env.store.work_lane_census_spec_ids())
        await passed.wait()
        return await inv.emit_if_changed()
    rig.scan, rig.worked = scan, worked
    await scan()
    await worked(advance=0)
    return rig


def _evidence(name, value):
    if os.environ.get("PENTACLE_GATE_EVIDENCE_DIR"):
        (Path(os.environ["PENTACLE_GATE_EVIDENCE_DIR"]) / name).write_text(json.dumps(value) + "\n")


def test_inert_scans_and_worked_pass_do_not_rebroadcast(tmp_path, monkeypatch):
    async def body(env):
        rig = await _rig(env, tmp_path / "memory", monkeypatch)
        baseline = list(rig.frames)
        for _ in range(K):
            await rig.scan()
        await rig.worked()
        inert = rig.frames[len(baseline):]
        sample = {"lanes": LANES, "inline_members": sum(len(l["members"]) for l in baseline[-1]["lanes"]),
                  "inert_scans": K, "worked_passes": 1, "emits": len(inert),
                  "bytes": sum(len(json.dumps(f).encode()) for f in inert),
                  "frame_bytes": len(json.dumps(baseline[-1]).encode())}
        _evidence("b16-inert.json", sample)
        print("B16 inert sample", json.dumps(sample))
        assert sample["inline_members"] == LANES * MEMBERS
        assert sample["emits"] == 0, sample

        # (b) values stay current: the next real change carries this pass's clocks, and so does the read.
        rig.items[0].joinpath("summary.md").write_text("---\nepic: epic_g00\n---\n**Status** — A changed member.\n")
        assert await rig.scan() is True and len(rig.frames) == len(baseline) + 1
        stamp = iso(rig.clock[0])
        listed = await rig.inv.list()
        for frame in (rig.frames[-1], listed):
            assert frame["work_index"]["snapshot_at"][:19] == stamp[:19]
            assert frame["work_index"]["last_sweep_at"][:19] == stamp[:19]
            member = next(m for l in frame["lanes"] for m in l["members"] if m["spec_id"] == "spec_demo__l00m0")
            assert member["observation"]["observed_at"][:19] == stamp[:19]
            assert member["worked"]["as_of"][:19] == iso(rig.clock[0] - 60)[:19]
    run(body)


def test_each_real_change_pushes_exactly_one_frame(tmp_path, monkeypatch):
    async def body(env):
        rig = await _rig(env, tmp_path / "memory", monkeypatch)
        frame = lambda: next(l for l in rig.frames[-1]["lanes"] if l["lane_id"] == rig.lanes[0]["lane_id"])

        async def once(change):
            before = len(rig.frames)
            await change()
            assert len(rig.frames) == before + 1, change.__name__
            assert await rig.inv.emit_if_changed() is False

        async def member_status():
            (rig.root / "work" / "in_progress").mkdir()
            rig.items[1].rename(rig.root / "work" / "in_progress" / rig.items[1].name)
            await rig.scan()

        async def member_missing():
            shutil.rmtree(rig.items[2])
            await rig.scan()

        async def eta_edge():
            await rig.scan(advance=7200)
            assert (frame()["lead"]["eta_stale"], frame()["stale"]) == (True, False)

        async def stale_edge():
            await rig.scan(advance=25 * 3600)
            assert frame()["stale"] is True

        async def worked_change():
            rig.metrics["seats"] = 2
            await rig.worked()

        async def lane_added():
            lane = (await env.adopt(key="stream:clock-new", state="paused", owner="operator"))["lane"]
            await rig.inv.emit_if_changed()
            assert lane["lane_id"] in {l["lane_id"] for l in rig.frames[-1]["lanes"]}

        assert (frame()["lead"]["eta_stale"], frame()["stale"]) == (False, False)
        for change in (member_status, member_missing, eta_edge, stale_edge, worked_change, lane_added):
            await once(change)
    run(body)
