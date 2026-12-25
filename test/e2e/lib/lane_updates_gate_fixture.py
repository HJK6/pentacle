#!/usr/bin/env python3
"""Seed two synthetic lanes and a lane updates feed for the web gate's disposable daemon.

Run with the daemon STOPPED, against the gate's own scratch folder:

    python3 lane_updates_gate_fixture.py --scratch <gate scratch> --db <scratch>/sessions.db --memory-root <scratch>/memory

The feed rows are written by the daemon's own code: a charter and items in the memory root are observed, two lanes are
adopted through the assistant operation path, then items change stage, one gets an expected wait and one lane records a
decision. Every name is synthetic. The script refuses any folder that is not a gate scratch folder under the system
temporary directory, so it can never write to a real memory root or database.

Prints one JSON line describing the seeded lanes, goals and rows for the scenario to check against.

With --append-decision TEXT, run again with the daemon stopped after a seed, it records one more decision on the first
lane, the way a row arrives while a Web page is away, and prints that lane's id.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
SERVICE_DIR = ROOT / 'services' / 'chat-stream-v2'

ASSISTANT = 'local:web-gate-lanes-assistant'
LANES = [
    # adoption key, lane title, charter name, goal title, items: (name, title, final stage, done text or blocker)
    ('request:gate-harbor', 'Harbor crossing', 'harbor_bridge', 'Open the harbor bridge', [
        ('deck', 'Lay the bridge deck', 'completed', 'The bridge deck is laid.'),
        ('rails', 'Fit the rails', 'blocked', 'The rails wait for steel.'),
        ('lights', 'Hang the lights', 'blocked', 'The crane is booked.'),
        ('paint', 'Paint the towers', 'completed', 'The towers are painted.'),
    ]),
    ('request:gate-orchard', 'Orchard rows', 'orchard_rows', 'Plant the orchard rows', [
        ('soil', 'Test the soil', 'completed', 'The soil test is back.'),
        ('saplings', 'Order the saplings', 'completed', 'The saplings are ordered.'),
        # Enough finished rows that the all-lanes list has a second page of 30.
        *[(f'row{n:02d}', f'Plant row {n}', 'completed', f'Row {n} is planted.') for n in range(1, 31)],
        # One item still to do, so the daemon's lifecycle sweep after its start never closes the lane as finished (a lane
        # with no unfinished work becomes done and leaves the inventory). It stays in the backlog and writes no row.
        ('fence', 'Mend the fence', 'backlog', None),
    ]),
]
WAIT = ('rails', 'The steel arrives on Monday.', '2027-01-18T00:00:00Z')
DECISION = ('request:gate-harbor', 'Build the deck in steel.')
ROOT_SESSION = 'web-gate-lanes-root'


def refuse(message: str) -> None:
    print(json.dumps({'error': message}), file=sys.stderr)
    raise SystemExit(2)


def guarded_paths(args) -> tuple[Path, Path, Path]:
    """Fail closed unless every path is inside one gate scratch folder made by web_gate.js."""
    try:
        scratch = Path(args.scratch).resolve(strict=True)
    except OSError:
        refuse('scratch folder does not exist')
    temp = Path(tempfile.gettempdir()).resolve()
    if scratch.parent != temp or not scratch.name.startswith('pentacle-web-gate-') or scratch.name.startswith('pentacle-web-gate-chrome-'):
        refuse('not a web gate scratch folder')
    memory = Path(args.memory_root).resolve()
    db = Path(args.db).resolve()
    if memory != scratch / 'memory':
        refuse('memory root is not the gate scratch memory root')
    if db.parent != scratch:
        refuse('database is not in the gate scratch folder')
    if os.environ.get('PENTACLE_MEMORY_ROOT') and Path(os.environ['PENTACLE_MEMORY_ROOT']).resolve() != memory:
        refuse('PENTACLE_MEMORY_ROOT names another root')
    return scratch, memory, db


def write_goal(memory: Path, lane_id: str, name: str, title: str) -> None:
    path = memory / 'epics' / f'{name}.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {'id': f'epic_{name}', 'type': 'epic', 'title': title, 'summary': 'A synthetic gate outcome.',
            'lane_id': lane_id, 'rank': 1000, 'icon': 'cube'}
    path.write_text('---\n' + '\n'.join(f'{key}: {json.dumps(value)}' for key, value in meta.items())
                    + '\n---\n## Goal\n\nThe synthetic gate lane has its updates.\n')


def write_item(memory: Path, name: str, title: str, epic: str) -> Path:
    path = memory / 'work' / 'backlog' / f'gate__{name}'
    path.mkdir(parents=True, exist_ok=True)
    (path / 'spec.md').write_text(f'---\nid: spec_gate__{name}\ntitle: {title}\nepic: {epic}\n---\n## Acceptance Criteria\n- [ ] Inspect.\n')
    (path / 'summary.md').write_text(f'---\nepic: {epic}\n---\n**Status** — Inspect the synthetic item.\n')
    return path


def move(path: Path, stage: str, text: str) -> Path:
    target = path.parents[1] / stage / path.name
    target.parent.mkdir(exist_ok=True)
    path.rename(target)
    summary = target / 'summary.md'
    head = summary.read_text().split('**Status**')[0]
    if stage == 'blocked':
        summary.write_text(head + f'**Status** — Waiting on supplies.\n**Next action** — Check the delivery.\n**Blockers** — {text}\n')
    else:
        summary.write_text(head + f'**Status** — {text}\n**Next action** — Check the delivery.\n**Blockers** — None.\n')
    return target


async def seed(memory: Path, db: Path) -> dict:
    sys.path[:0] = [str(SERVICE_DIR), str(SERVICE_DIR.parent)]
    from module_paths import install as install_module_paths
    install_module_paths()
    from _shared.operator_auth import ConnectionTrust
    from _shared.work_goals import derive_lane_id
    from main import assemble_server, assemble_sessions
    from _shared.specs_service import SpecsSubsystem
    from store import Store
    from work_lanes_projection import WorkLanesInventory

    store = Store(str(db))
    store.start()
    try:
        composite, op, root_id, root = await assistant(store)
        source = SpecsSubsystem(memory_root=str(memory), session_summaries=lambda: [], changed_callback=lambda _: None, debounce_s=0)

        async def reconcile():
            await store.reconcile_work_observations(source.scan_work_observations(), settle_s=0, sweep=True)

        lanes, items = [], {}
        for key, title, name, goal_title, members in LANES:
            lane_id = derive_lane_id(ASSISTANT, key)
            write_goal(memory, lane_id, name, goal_title)
            for item, item_title, _, _ in members:
                items[item] = write_item(memory, item, item_title, f'epic_{name}')
            lanes.append((key, title, name, lane_id))
        await reconcile()
        for key, title, name, lane_id in lanes:
            lead = await store.open_session('local', 'web-gate-lead-' + name.replace('_', '-'), provider='claude', role='lead',
                                            parent_stream_id=root_id, visibility='hidden')
            reply = await op('adopt', {'adoption_key': key, 'title': title, 'icon': 'flask', 'summary': 'A synthetic gate lane.', 'owner_kind': 'fd',
                                       'work_state': 'active', 'visible_chat': {'stream_id': ASSISTANT}, 'goals': [f'epic_{name}'],
                                       'no_spec_reason': None,
                                       'lead': {'stream_id': 'local:web-gate-lead-' + name.replace('_', '-'), 'generation': lead['session_generation']}})
            assert reply['lane']['lane_id'] == lane_id, reply
        await reconcile()
        for *_, members in LANES:
            for item, _, stage, text in members:
                if stage != 'backlog':
                    items[item] = move(items[item], stage, text)
        await reconcile()

        sessions = assemble_sessions(store, tmux=None, local_host='local')
        await sessions.refresh()
        server = assemble_server(host='127.0.0.1', port=0, store=store, sessions=sessions, local_host='local')
        server.assistant_composite = composite
        server.work_lanes = WorkLanesInventory(store, sessions, server.broadcast)

        class Peer:
            remote_address = ('127.0.0.1', 1)
            request_headers = {}
        peer = Peer()
        await server._dispatch(json.dumps({'type': 'hello', 'capabilities': {'work_lanes_v1': True, 'work_lane_updates_v1': True}}), websocket=peer)
        server._connection_trust[peer] = ConnectionTrust('v2', 'gate-seed-operator', 'pentacle')
        item, reason, until = WAIT
        wait, = await server._dispatch(json.dumps({'type': 'work.defer', 'request_id': 'gate-wait', 'spec_id': f'spec_gate__{item}',
                                                   'expected_wait': True, 'until': until, 'reason': reason}), websocket=peer)
        if wait.get('type') != 'work.defer.ok':
            raise RuntimeError(f'wait refused: {wait}')
        if server.work_lanes._task is not None:
            await server.work_lanes._task
        key, summary = DECISION
        await decide(store, op, derive_lane_id(ASSISTANT, key), 'gate-decision', summary)
        page = await server.work_lanes.feed({'type': 'work_lanes.updates', 'limit': 50})
        await composite.stop()
        return {'lanes': [{'lane_id': lane_id, 'title': title} for _, title, _, lane_id in lanes],
                'rows': [{key: row[key] for key in ('seq', 'update_id', 'lane_id', 'goal_id', 'kind', 'text')} for row in page['rows']],
                'head': page['head'], 'new_total': page['new_total']}
    finally:
        store.stop()


async def assistant(store, prefix: str = 'gate'):
    """The gate's assistant over the scratch store, and its operation path as the root session (request ids `prefix`-n)."""
    from assistant_composite import AssistantComposite, AssistantCompositeConfig
    root = await store.open_session('local', ROOT_SESSION, provider='codex', pane_pid='4242', visibility='hidden')
    root_id = 'local:' + ROOT_SESSION
    config = AssistantCompositeConfig.from_env({
        'PENTACLE_ASSISTANT_COMPOSITE_ENABLED': '1', 'PENTACLE_ASSISTANT_STRICT_PUBLICATION': '0',
        'PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID': ASSISTANT,
        'PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID': root_id,
        'PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION': root['session_generation'],
    })
    composite = AssistantComposite(store, config=config)
    await composite.ensure_projection()
    seq = 0

    async def op(operation, payload, **extra):
        nonlocal seq
        seq += 1
        msg = {'type': 'assistant.operation', 'request_id': f'{prefix}-{seq}', 'composite_stream_id': ASSISTANT, 'dispatch_id': 'none',
               'operation': 'work_lane.' + operation, 'payload': payload,
               '_auth_context': {'token_verified': True, 'stream_id': root_id, 'session_generation': root['session_generation']}, **extra}
        reply = await composite.operation(msg, actor_stream_id=root_id)
        if not str(reply.get('type', '')).endswith('.ok'):
            raise RuntimeError(f'{operation} refused: {reply}')
        return reply
    return composite, op, root_id, root


async def decide(store, op, lane_id: str, source_id: str, summary: str) -> None:
    version = (await store.get_work_lane(lane_id))['lane']['version']
    await op('update', {'kind': 'major_decision', 'source_id': source_id, 'summary': summary}, lane_id=lane_id, expected_lane_version=version)


async def append_decision(db: Path, summary: str) -> dict:
    """One more decision on the first lane of an earlier seed, written while the daemon is stopped."""
    sys.path[:0] = [str(SERVICE_DIR), str(SERVICE_DIR.parent)]
    from module_paths import install as install_module_paths
    install_module_paths()
    from _shared.work_goals import derive_lane_id
    from store import Store

    store = Store(str(db))
    store.start()
    try:
        composite, op, _, _ = await assistant(store, 'gate-away')
        lane_id = derive_lane_id(ASSISTANT, DECISION[0])
        await decide(store, op, lane_id, 'gate-decision-away', summary)
        await composite.stop()
        return {'lane_id': lane_id, 'summary': summary}
    finally:
        store.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--scratch', required=True)
    parser.add_argument('--db', required=True)
    parser.add_argument('--memory-root', required=True)
    parser.add_argument('--append-decision', metavar='TEXT')
    args = parser.parse_args()
    _, memory, db = guarded_paths(args)
    if args.append_decision is not None:
        if not db.exists():
            refuse('nothing seeded in this gate scratch folder')
        print(json.dumps(asyncio.run(append_decision(db, args.append_decision))))
        return
    print(json.dumps(asyncio.run(seed(memory, db))))


if __name__ == '__main__':
    main()
