#!/usr/bin/env python3
"""Seed two synthetic lanes, one with slices, for a real-daemon proof of the Web slices read.

Run with the daemon STOPPED, against a gate scratch folder (the same guard as lane_updates_gate_fixture.py):

    python3 lane_slices_wire_fixture.py --scratch <gate scratch> --db <scratch>/sessions.db --memory-root <scratch>/memory

The daemon's own code writes everything: goals and items in the memory root are observed, the lanes are adopted through
the assistant operation path, and the slices are made and linked by its `work_lane.slice` operation, in an order that is
not the names' order. Every name is synthetic. Prints one JSON line with the lanes, the slices in creation order and the
links from goal to slice.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lane_updates_gate_fixture import ASSISTANT, SERVICE_DIR, assistant, guarded_paths, write_goal, write_item  # noqa: E402

LANES = [
    # adoption key, lane title, goals: (charter name, goal title, item name, item title)
    ('request:wire-canal', 'Canal locks', [
        ('canal_upper', 'Open the upper lock', 'upper_gate', 'Hang the upper gate'),
        ('canal_lower', 'Open the lower lock', 'lower_gate', 'Hang the lower gate'),
        ('canal_towpath', 'Gravel the towpath', 'towpath', 'Spread the gravel'),
    ]),
    ('request:wire-meadow', 'Meadow path', [
        ('meadow_stile', 'Build the stile', 'stile', 'Cut the stile posts'),
    ]),
]
# Made in this order, which is not the names' order; the third goal stays in no slice.
SLICES = [('Upper basin', 'canal_upper'), ('Lower basin', 'canal_lower')]


async def seed(memory: Path, db: Path) -> dict:
    sys.path[:0] = [str(SERVICE_DIR), str(SERVICE_DIR.parent)]
    from module_paths import install as install_module_paths
    install_module_paths()
    from _shared.specs_service import SpecsSubsystem
    from _shared.work_goals import derive_lane_id, goal_id
    from store import Store

    store = Store(str(db))
    store.start()
    try:
        composite, op, root_id, _ = await assistant(store, 'wire')
        source = SpecsSubsystem(memory_root=str(memory), session_summaries=lambda: [], changed_callback=lambda _: None, debounce_s=0)

        async def reconcile():
            await store.reconcile_work_observations(source.scan_work_observations(), settle_s=0, sweep=True)

        lanes = []
        for key, title, goals in LANES:
            lane_id = derive_lane_id(ASSISTANT, key)
            for name, goal_title, item, item_title in goals:
                write_goal(memory, lane_id, name, goal_title)
                write_item(memory, item, item_title, f'epic_{name}')
            lanes.append((key, title, lane_id, goals))
        await reconcile()
        for key, title, lane_id, goals in lanes:
            seat = 'wire-lead-' + key.split('-')[-1]
            lead = await store.open_session('local', seat, provider='claude', role='lead', parent_stream_id=root_id, visibility='hidden')
            reply = await op('adopt', {'adoption_key': key, 'title': title, 'icon': 'flask', 'summary': 'A synthetic wire lane.', 'owner_kind': 'fd',
                                       'work_state': 'active', 'visible_chat': {'stream_id': ASSISTANT},
                                       'goals': [f'epic_{name}' for name, *_ in goals], 'no_spec_reason': None,
                                       'lead': {'stream_id': 'local:' + seat, 'generation': lead['session_generation']}})
            assert reply['lane']['lane_id'] == lane_id, reply
        await reconcile()

        lane_id = lanes[0][2]

        async def slice_op(payload):
            version = (await store.get_work_lane(lane_id))['lane']['version']
            return await op('slice', payload, lane_id=lane_id, expected_lane_version=version)

        made, links = [], {}
        for name, charter in SLICES:
            created = await slice_op({'action': 'create', 'name': name})
            sid = created['event']['payload']['slice_id']
            made.append({'slice_id': sid, 'name': name})
            links[goal_id(f'epic_{charter}')] = sid
        for goal, sid in links.items():
            await slice_op({'action': 'set', 'goal_id': goal, 'slice_id': sid})
        await composite.stop()
        return {'lanes': [{'lane_id': lane, 'title': title} for _, title, lane, _ in lanes],
                'slices': made, 'links': links, 'loose_goal': goal_id(f'epic_{LANES[0][2][2][0]}')}
    finally:
        store.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--scratch', required=True)
    parser.add_argument('--db', required=True)
    parser.add_argument('--memory-root', required=True)
    args = parser.parse_args()
    _, memory, db = guarded_paths(args)
    print(json.dumps(asyncio.run(seed(memory, db))))


if __name__ == '__main__':
    main()
