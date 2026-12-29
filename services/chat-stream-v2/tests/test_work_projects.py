"""Project writes and reads through the store, dispatcher, loopback and installed CLI.

The disposable SQLite/seat fixtures exercise authority, replay, membership, frame
and reply bounds on Darwin and Linux. Controls mutate those boundaries and compare
with these passing tests; the loopback CLI uses the real transport with synthetic
credentials. The upgrade case needs Git and the frozen prior commit. No live daemon,
external service, installed client or production data is part of this suite.
"""
import json

import pytest

from test_work_lanes import FD, run
from test_assistant_prose_mirror import ASSISTANT
from work_lanes_projection import build_frame
from sessions import VerbError

async def project_read(env, verb, **fields):
    from main import assemble_server
    if not hasattr(env, '_projects_read_server'):
        env._projects_read_server = assemble_server(store=env.store, sessions=None, local_host='fixture-root')
        env._projects_read_server.work_lanes = object()
    server = env._projects_read_server
    return await server.handlers['work_projects.' + verb]({**fields, '_auth_context': {'operator_authenticated': True}})

async def op(env, operation, payload, *, request='project-request', project=None, version=None):
    msg = {'type': 'assistant.operation', 'request_id': request, 'composite_stream_id': ASSISTANT,
           'dispatch_id': 'none', 'operation': 'work_project.' + operation, 'payload': payload,
           '_auth_context': {'token_verified': True, 'stream_id': FD, 'session_generation': env.gen}}
    if project is not None:
        msg.update(project_id=project, expected_project_version=version)
    return await env.composite.operation(msg, actor_stream_id=FD)

async def two_lanes(env, name='x'):
    """Ids of two new paused lanes: the fewest a project may hold."""
    return [(await env.adopt(key=f'request:{name}-{side}', state='paused'))['lane']['lane_id'] for side in ('one', 'two')]


async def seed_old_projects(env, titles, lanes=()):
    """Rows and create events from before a project needed two unfinished lanes."""
    def write(conn):
        for title in titles:
            pid = 'wp-old-' + title.replace(' ', '-').lower()
            conn.execute('INSERT INTO v2_work_projects VALUES (?,?,?,?,?,?,?,?,NULL)',
                         (pid, ASSISTANT, title, 'key', json.dumps(list(lanes)), 1, '2026-01-01', '2026-01-01'))
            conn.execute('INSERT INTO v2_work_project_events VALUES (?,?,?,?,?,?,?,?,?,?)',
                         ('create-' + pid, pid, ASSISTANT, 'create', FD, env.gen, None, '{}', 'old', '2026-01-01'))
        conn.commit()
    await env.store.submit(write)
    return ['wp-old-' + title.replace(' ', '-').lower() for title in titles]


async def set_work_state(env, lane_id, state):
    def write(conn):
        conn.execute('UPDATE v2_assistant_composite_lanes SET work_state=? WHERE lane_id=?', (state, lane_id))
        conn.commit()
    await env.store.submit(write)


async def seed_harness_lanes(store, stream_id):
    lanes = ['wl-harness-one', 'wl-harness-two']
    def write(conn):
        conn.executemany("INSERT INTO v2_assistant_composite_lanes (lane_id,stream_id,phase,title,icon,work_state,"
                         "created_at,updated_at) VALUES (?,?,'discussion',?,'cube','paused','2026-01-01','2026-01-01')",
                         [(lane_id, stream_id, lane_id) for lane_id in lanes])
        conn.commit()
    await store.submit(write)
    return lanes


def test_create_assigns_a_stable_id_and_version_one():
    async def body(env):
        lanes = await two_lanes(env)
        payload = {'title': '  Product  ', 'icon': 'pentacle', 'lanes': lanes}
        project = (await op(env, 'create', payload))['project']
        assert project['project_id'].startswith('wp-') and len(project['project_id']) == 27
        assert (project['title'], project['version'], project['lanes']) == ('Product', 1, lanes)
        assert (await project_read(env, 'list'))['projects'] == [{**project, 'open_lanes': 2}]
        assert (await project_read(env, 'show', project_id=project['project_id']))['events_total'] == 1
        rows, index = await env.store.work_lane_snapshot()
        frame = build_frame(rows, {}, work_index=index)
        assert [lane['project_id'] for lane in frame['lanes']] == [project['project_id']] * 2
        assert frame['projects'] == [{'project_id': project['project_id'], 'title': 'Product', 'icon': 'pentacle',
                                      'version': 1, 'lanes': lanes}]
        renamed = await op(env, 'set_text', {'title': 'Renamed'}, request='rename', project=project['project_id'], version=1)
        assert renamed['project']['version'] == 2 and renamed['project']['icon'] == 'pentacle'
        for invalid_icon in (None, 'unknown'):
            with pytest.raises(VerbError) as refused:
                await op(env, 'set_text', {'icon': invalid_icon}, request='bad-icon', project=project['project_id'], version=2)
            assert refused.value.code == 'work_project_icon_invalid' and '"Renamed"' in str(refused.value)
        reicon = await op(env, 'set_text', {'icon': 'shield'}, request='icon', project=project['project_id'], version=2)
        assert reicon['project']['project_id'] == project['project_id'] and reicon['project']['version'] == 3
        retry = await op(env, 'create', payload)
        assert retry['duplicate'] and retry['project']['title'] == 'Renamed'
        removed = await op(env, 'remove', {}, request='remove', project=project['project_id'], version=3)
        assert removed['project']['removed_at'] and removed['project']['lanes'] == []
        assert (await op(env, 'remove', {}, request='remove', project=project['project_id'], version=3))['duplicate']
        assert not (await project_read(env, 'list'))['projects']
        with pytest.raises(ValueError, match='work_project_not_found'):
            await op(env, 'set_text', {'title': 'Too late'}, request='after-remove', project=project['project_id'], version=4)
        with pytest.raises(ValueError, match='work_project_idempotency_conflict'):
            await op(env, 'create', {'title': 'Different', 'icon': 'key'})
    run(body)

def test_project_reads_are_bounded_and_paged():
    async def body(env):
        await seed_old_projects(env, [f'Product {i}' for i in range(201)])
        first = await project_read(env, 'list')
        assert len(first['projects']) == 200 and first['next_after_project_id']
        second = await project_read(env, 'list', after_created_at=first['next_after_created_at'], after_project_id=first['next_after_project_id'])
        assert len(second['projects']) == 1 and second['next_after_project_id'] is None
        pid = first['projects'][0]['project_id']
        def seed(conn):
            # Synthetic maximum-size history: a real project has only one create.
            event = conn.execute('SELECT * FROM v2_work_project_events WHERE project_id=?', (pid,)).fetchone()
            lane_ids = ['wl-' + f'{i:024x}' for i in range(64)]
            payload = json.dumps({'title': '😀' * 60, 'icon': 'pentacle', 'lanes': lane_ids})
            conn.execute('UPDATE v2_work_projects SET title=?, lanes_json=? WHERE project_id=?', ('😀' * 60, json.dumps(lane_ids), pid))
            for i in range(150):
                conn.execute('INSERT INTO v2_work_project_events VALUES (?,?,?,?,?,?,?,?,?,?)',
                             (f'{i:03}' + '😀' * 197, pid, event['stream_id'], 'create', event['actor_stream_id'],
                              event['actor_generation'], None, payload, event['payload_digest'], f'9999-{i:03}'))
            conn.commit()
        await env.store.submit(seed)
        shown = await project_read(env, 'show', project_id=pid)
        assert shown['events_total'] == 151 and len(shown['events']) == 100
        assert all(len(event['event_id']) == 200 and len(event['payload']['lanes']) == 64 for event in shown['events'])
        assert [event['created_at'] for event in shown['events']] == sorted(event['created_at'] for event in shown['events'])
        assert len(json.dumps({'project': shown['project'], 'events': shown['events']}, ensure_ascii=False).encode()) < 4194304
    run(body)


def test_titles_icons_membership_and_version_rules():
    async def body(env):
        lanes, others = await two_lanes(env), await two_lanes(env, 'other')
        first = (await op(env, 'create', {'title': 'straße', 'icon': 'shield', 'lanes': lanes}, request='one'))['project']
        for title in ('STRASSE',):
            with pytest.raises(ValueError, match='work_project_title_conflict'):
                await op(env, 'create', {'title': title, 'icon': 'key', 'lanes': others}, request='conflict')
        for title in ('', 'bad\x01title'):
            with pytest.raises(ValueError, match='work_project_title_invalid'):
                await op(env, 'create', {'title': title, 'icon': 'key'}, request='bad-title')
        for payload in ({}, {'icon': None}, {'icon': ''}, {'icon': 7}, {'icon': 'unknown'}):
            with pytest.raises(VerbError) as refused:
                await op(env, 'create', {'title': 'Another', 'lanes': others, **payload}, request='bad-icon')
            assert refused.value.code == 'work_project_icon_invalid' and '"Another"' in str(refused.value)
        with pytest.raises(VerbError, match='work_project_lane_conflict'):
            await op(env, 'create', {'title': 'Another', 'icon': 'key', 'lanes': [others[0], lanes[0]]}, request='conflict-lane')
        with pytest.raises(ValueError, match='work_project_lane_not_found'):
            await op(env, 'create', {'title': 'Another', 'icon': 'key', 'lanes': ['unknown']}, request='unknown-lane')
        for bad in ([others[0]] * 2, 'wrong', [1], ['x'] * 65):
            with pytest.raises(ValueError, match='work_project_payload_invalid'):
                await op(env, 'set_lanes', {'lanes': bad}, request='bad-lanes', project=first['project_id'], version=1)
        with pytest.raises(ValueError, match='work_project_version_conflict'):
            await op(env, 'set_lanes', {'lanes': []}, request='stale', project=first['project_id'], version=0)
        ordered = [others[0], lanes[1], lanes[0]]
        updated = await op(env, 'set_lanes', {'lanes': ordered}, request='ordered', project=first['project_id'], version=1)
        assert updated['project']['lanes'] == ordered
        rows, index = await env.store.work_lane_snapshot()
        frame = build_frame(rows, {}, work_index=index)
        assert frame['projects'][0]['lanes'] == ordered
        with pytest.raises(ValueError, match='work_project_idempotency_conflict'):
            await op(env, 'set_lanes', {'lanes': []}, request='ordered', project=first['project_id'], version=1)
        await op(env, 'remove', {}, request='gone', project=first['project_id'], version=2)
        assert build_frame(*(await env.store.work_lane_snapshot())[:1], {})['projects'] == []
    run(body)


@pytest.mark.parametrize('operation', ['create', 'set_text', 'set_lanes', 'remove'])
def test_project_write_fault_leaves_nothing_behind(operation):
    async def body(env):
        lanes, others = await two_lanes(env), await two_lanes(env, 'other')
        project = None
        if operation != 'create':
            project = (await op(env, 'create', {'title': 'Before', 'icon': 'key', 'lanes': lanes}, request='before'))['project']
        before = await project_read(env, 'list')
        shown_before = await project_read(env, 'show', project_id=project['project_id']) if project else None
        def fault(stage):
            raise RuntimeError(stage)
        payload = {'create': {'title': 'Failure', 'icon': 'key', 'lanes': others}, 'set_text': {'title': 'Changed'},
                   'set_lanes': {'lanes': others}, 'remove': {}}[operation]
        env.store._work_project_fault = fault
        try:
            with pytest.raises(RuntimeError):
                await op(env, operation, payload, request='fault',
                         project=project['project_id'] if project else None, version=1 if project else None)
        finally:
            env.store._work_project_fault = None
        assert await project_read(env, 'list') == before
        if project:
            assert await project_read(env, 'show', project_id=project['project_id']) == shown_before
    run(body)


def test_project_fields_are_admitted_only_where_they_belong():
    async def body(env):
        for operation in ('work_project.create', 'work_lane.set_text'):
            for field in ('project_id', 'expected_project_version'):
                msg = {'type': 'assistant.operation', 'request_id': 'bad', 'composite_stream_id': ASSISTANT,
                       'dispatch_id': 'none', 'operation': operation, 'payload': {}, field: 'unexpected',
                       '_auth_context': {'token_verified': True, 'stream_id': FD, 'session_generation': env.gen}}
                with pytest.raises(ValueError, match='assistant_operation_payload_invalid'):
                    await env.composite.operation(msg, actor_stream_id=FD)
    run(body)


def test_project_write_authority_version_and_replay_match_lane_writes():
    async def body(env):
        result = await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': await two_lanes(env)})
        project = result['project']['project_id']
        for version in (None, True):
            with pytest.raises(ValueError, match='work_project_operation_invalid'):
                await op(env, 'remove', {}, request='bad-version', project=project, version=version)
        with pytest.raises(ValueError, match='work_project_operation_invalid'):
            await op(env, 'create', {'title': 'Other', 'icon': 'key'}, request='x' * 201)
        stranger, gen = await env.seat('stranger')
        msg = {'type': 'assistant.operation', 'request_id': 'project-request', 'composite_stream_id': ASSISTANT,
               'dispatch_id': 'none', 'operation': 'work_project.create', 'payload': {'title': 'Product', 'icon': 'key'},
               '_auth_context': {'token_verified': True, 'stream_id': stranger, 'session_generation': gen}}
        with pytest.raises(ValueError, match='work_project_actor_unverified'):
            await env.composite.operation(msg, actor_stream_id=stranger)
    run(body)


def test_project_writes_never_touch_lane_rows():
    async def body(env):
        lanes = await two_lanes(env)
        before = await env.store.get_work_lane(lanes[0])
        created = await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': lanes})
        pid = created['project']['project_id']
        await op(env, 'set_text', {'title': 'Changed'}, request='text', project=pid, version=1)
        await op(env, 'set_lanes', {'lanes': lanes[::-1]}, request='lanes', project=pid, version=2)
        await op(env, 'remove', {}, request='remove', project=pid, version=3)
        after = await env.store.get_work_lane(lanes[0])
        assert before['lane'] == after['lane'] and before['events'] == after['events']
    run(body)


def test_text_that_cannot_be_encoded_fails_and_writes_nothing(monkeypatch):
    import store_assistant_binding
    async def body(env):
        original = store_assistant_binding._binding_conn
        def should_not_read(*args, **kwargs):
            raise AssertionError('actor lookup reached before digest')
        monkeypatch.setattr(store_assistant_binding, '_binding_conn', should_not_read)
        with pytest.raises(UnicodeEncodeError):
            await op(env, 'create', {'title': '\ud800', 'icon': 'key'})
        monkeypatch.setattr(store_assistant_binding, '_binding_conn', original)
        assert (await project_read(env, 'list'))['projects'] == []
        created = await op(env, 'create', {'title': '😀' * 20, 'icon': 'key', 'lanes': await two_lanes(env)}, request='astral')
        assert created['project']['title'] == '😀' * 20
    run(body)


def test_project_command_round_trip_through_daemon(tmp_path):
    import hashlib
    from main import assemble_server, assemble_sessions
    from store import STREAM_TOKEN_HASH_VERSION
    from work_lanes_projection import WorkLanesInventory
    from test_work_lane_progress_socket import cli_call
    async def body(env):
        token_hash = hashlib.sha256(b'fixture-lane-token').hexdigest()
        assert await env.store.grant_stream_token('fixture-root', 'visible', token_hash, STREAM_TOKEN_HASH_VERSION) == 'ok'
        lanes = await two_lanes(env)
        sessions = assemble_sessions(env.store, tmux=None, local_host='fixture-root')
        await sessions.refresh()
        server = assemble_server(port=0, store=env.store, sessions=sessions, local_host='fixture-root')
        server.assistant_composite = env.composite
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
        try:
            port = await server.bind()
            result = await cli_call(port, tmp_path, 'create', '--title', 'Product', '--icon', 'key', '--lane', lanes[0], '--lane', lanes[1], '--request-id', 'create', command='work-project')
            project_id = result['project']['project_id']
            for kind, identity in [('project', project_id), ('lane', lanes[0])]:
                refused = await cli_call(port, tmp_path, 'set-text', identity, '--title', 'x' * 21,
                                         '--expected-version', '1', '--request-id', 'long-' + kind,
                                         command='work-' + kind, expected_status=1)
                assert refused['error_code'] == f'work_{kind}_title_too_long'
                assert f'shorter {kind} name' in refused['error'] and '20' in refused['error']
            listed = await cli_call(port, tmp_path, 'list', '--json', command='work-project')
            assert listed['projects'][0]['project_id'] == project_id
            shown = await cli_call(port, tmp_path, 'show', project_id, '--json', command='work-project')
            assert shown['project']['lanes'] == lanes and shown['project']['open_lanes'] == 2
            lane_list = await cli_call(port, tmp_path, 'list', '--json')
            lane_show = await cli_call(port, tmp_path, 'show', lanes[0], '--json')
            assert lane_list['lanes'][0]['project_id'] == project_id
            assert lane_show['projection']['project_id'] == project_id
        finally:
            await server.close()
    run(body, str(tmp_path / 'projects.db'))


def test_event_records_accepted_values_and_replay_after_removal():
    async def body(env):
        payload = {'title': ' ' * 2000 + 'A' + ' ' * 2000 + 'Product' + ' ' * 2000, 'icon': 'key',
                   'lanes': await two_lanes(env)}
        created = await op(env, 'create', payload)
        pid = created['project']['project_id']
        assert created['event']['payload']['title'] == 'A Product'
        edited = await op(env, 'set_text', {'title': 'New'}, request='edit', project=pid, version=1)
        await op(env, 'remove', {}, request='remove', project=pid, version=2)
        replay = await op(env, 'set_text', {'title': 'New'}, request='edit', project=pid, version=1)
        assert replay['duplicate'] and replay['event'] == edited['event'] and replay['project']['removed_at']
        assert (await project_read(env, 'show', project_id=pid))['events_total'] == 3
        assert (await op(env, 'create', payload))['duplicate']
    run(body)


def test_empty_projects_never_appear_in_frame():
    async def body(env):
        lane = (await env.adopt(state='paused'))['lane']
        rows, index = await env.store.work_lane_snapshot()
        original = build_frame(rows, {}, work_index=index)
        await seed_old_projects(env, [f'Empty {i}' for i in range(48)])
        rows, index = await env.store.work_lane_snapshot()
        frame = build_frame(rows, {}, work_index=index)
        assert frame['projects'] == [] and frame['lanes'] == original['lanes']
        assert len((await project_read(env, 'list'))['projects']) == 48
    run(body)


def test_a_shown_project_sends_only_its_unfinished_lanes_that_fit():
    async def body(env):
        lanes = [*await two_lanes(env), (await env.adopt(key='request:third', state='paused'))['lane']['lane_id']]
        await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': lanes})
        rows, index = await env.store.work_lane_snapshot()
        assert build_frame(rows, {}, cap=0, work_index=index)['projects'] == []
        await set_work_state(env, lanes[1], 'done')
        rows, index = await env.store.work_lane_snapshot(include_done=True)
        assert build_frame(rows, {}, work_index=index)['projects'][0]['lanes'] == [lanes[0], lanes[2]]
    run(body)


def test_frame_rebuilds_after_project_writes_and_sends_only_changes(tmp_path):
    import asyncio
    from websockets.asyncio.client import connect
    from main import assemble_server, assemble_sessions
    from work_lanes_projection import WorkLanesInventory
    async def body(env):
        lanes, hidden = await two_lanes(env), await two_lanes(env, 'hidden')
        await set_work_state(env, hidden[1], 'done')
        old, = await seed_old_projects(env, ['Old'], hidden)
        sessions = assemble_sessions(env.store, tmux=None, local_host='fixture-root')
        await sessions.refresh()
        server = assemble_server(port=0, store=env.store, sessions=sessions, local_host='fixture-root')
        server.assistant_composite = env.composite
        inv = WorkLanesInventory(env.store, sessions, server.broadcast, refresh_min_s=0)
        server.work_lanes = inv
        async def changed():
            inv.refresh()
        env.composite.work_lanes_changed = changed
        try:
            port = await server.bind()
            async with connect(f'ws://127.0.0.1:{port}', ping_interval=None) as ws:
                assert json.loads(await ws.recv())['type'] == 'welcome'
                await ws.send(json.dumps({'type': 'hello', 'client': 'pentacle', 'capabilities': {'work_lanes_v1': True}, 'subscribe': {'snapshot': False}}))
                assert json.loads(await ws.recv())['type'] == 'ready'
                async def next_inventory():
                    while True:
                        frame = json.loads(await ws.recv())
                        if frame.get('type') == 'work_lanes.inventory':
                            return frame
                await inv.emit_if_changed()
                assert (await asyncio.wait_for(next_inventory(), 5))['projects'] == []
                created = await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': lanes})
                await asyncio.wait_for(inv._task, 5)
                frame = await asyncio.wait_for(next_inventory(), 5)
                assert frame['projects'][0]['project_id'] == created['project']['project_id']
                await op(env, 'set_text', {'title': 'Still hidden'}, request='hidden-edit', project=old, version=1)
                await asyncio.wait_for(inv._task, 5)
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(next_inventory(), 0.1)
                await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': lanes})
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(next_inventory(), 0.1)
        finally:
            await inv.stop()
            await server.close()
    run(body, str(tmp_path / 'project-frame.db'))


def test_title_whitespace_casefold_and_removed_title_reuse():
    async def body(env):
        lanes = await two_lanes(env)
        first = (await op(env, 'create', {'title': 'J3', 'icon': 'shield', 'lanes': lanes}, request='one'))['project']
        with pytest.raises(ValueError, match='work_project_title_conflict'):
            await op(env, 'create', {'title': 'J 3', 'icon': 'key', 'lanes': await two_lanes(env, 'other')}, request='two')
        def other_assistant(conn):
            from store_work_projects import _title_unique
            _title_unique(conn, 'J 3', 'other:assistant', None)
        await env.store.submit(other_assistant)
        renamed = await op(env, 'set_text', {'title': ' j 3 '}, request='rename', project=first['project_id'], version=1)
        assert renamed['project']['project_id'] == first['project_id'] and renamed['project']['title'] == 'j 3'
        await op(env, 'remove', {}, request='remove', project=first['project_id'], version=2)
        second = (await op(env, 'create', {'title': 'J3', 'icon': 'key', 'lanes': lanes}, request='two'))['project']
        assert second['project_id'] != first['project_id']
        assert len((await project_read(env, 'list', include_removed=True))['projects']) == 2
        assert (await project_read(env, 'show', project_id=first['project_id']))['project']['removed_at']
    run(body)


def test_lane_can_move_after_removal_or_replacement():
    async def body(env):
        a, b = await two_lanes(env)
        c, d = await two_lanes(env, 'other')
        e, f = await two_lanes(env, 'third')
        first = (await op(env, 'create', {'title': 'One', 'icon': 'key', 'lanes': [a, b, e]}, request='one'))['project']
        second = (await op(env, 'create', {'title': 'Two', 'icon': 'shield', 'lanes': [c, d]}, request='two'))['project']
        with pytest.raises(VerbError, match='work_project_lane_conflict') as exc:
            await op(env, 'set_lanes', {'lanes': [c, d, a]}, request='claim', project=second['project_id'], version=1)
        assert first['project_id'] in str(exc.value)
        await op(env, 'set_lanes', {'lanes': [b, e]}, request='free', project=first['project_id'], version=1)
        moved = await op(env, 'set_lanes', {'lanes': [c, d, a]}, request='claim', project=second['project_id'], version=1)
        assert moved['project']['lanes'] == [c, d, a]
        await op(env, 'remove', {}, request='remove', project=second['project_id'], version=2)
        moved_back = await op(env, 'set_lanes', {'lanes': [b, a]}, request='back', project=first['project_id'], version=2)
        assert moved_back['project']['lanes'] == [b, a]
    run(body)


def test_done_lane_is_accepted_and_routing_or_foreign_lanes_are_refused():
    from test_work_lanes import seed_legacy_done
    async def body(env):
        lane = (await env.adopt(state='paused'))['lane']
        from test_work_lanes_adoption import _admit_routing_lane
        await _admit_routing_lane(env, 'routing-only', 'Routing', 'request')
        with pytest.raises(ValueError, match='work_project_lane_not_found'):
            await op(env, 'create', {'title': 'Routing', 'icon': 'key', 'lanes': ['routing-only']}, request='routing')
        lanes = [*await two_lanes(env), lane['lane_id']]
        await seed_legacy_done(env, lane)
        created = await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': lanes})
        assert created['project']['lanes'] == lanes
        def foreign(conn):
            from store_work_projects import _lanes
            with pytest.raises(ValueError, match='work_project_lane_not_found'):
                _lanes(conn, [lane['lane_id']], 'other:assistant', None)
        await env.store.submit(foreign)
    run(body)


SENTENCE = ('A project needs at least two lanes that are not finished. A parked lane counts. '
            'One lane stands alone, without a project.')


async def refused_for_lanes(env, operation, payload, **kwargs):
    with pytest.raises(VerbError) as refused:
        await op(env, operation, payload, **kwargs)
    assert (refused.value.code, str(refused.value)) == ('work_project_needs_two_lanes', SENTENCE)


def test_a_one_lane_project_is_refused():
    async def body(env):
        lane = (await env.adopt(state='paused'))['lane']['lane_id']
        with pytest.raises(Exception, match='at least two lanes'):
            await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': [lane]})
    run(body)


def test_create_and_set_lanes_need_two_unfinished_lanes_and_a_parked_lane_counts():
    async def body(env):
        a, b = await two_lanes(env)
        c, done = await two_lanes(env, 'other')
        await set_work_state(env, done, 'done')
        for lanes in ({}, {'lanes': []}, {'lanes': [a]}, {'lanes': [a, done]}):
            await refused_for_lanes(env, 'create', {'title': 'Product', 'icon': 'key', **lanes}, request='refused')
        def park(conn):
            conn.execute("UPDATE v2_assistant_composite_lanes SET parked_at='2026-01-01T00:00:00Z',parked_reason='Later' WHERE lane_id=?", (b,))
            conn.commit()
        await env.store.submit(park)
        project = (await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': [a, b, done]}))['project']
        for lanes in ([], [b], [done, c]):
            await refused_for_lanes(env, 'set_lanes', {'lanes': lanes}, request='fewer', project=project['project_id'], version=1)
        assert (await project_read(env, 'list'))['projects'] == [{**project, 'open_lanes': 2}]
        changed = await op(env, 'set_lanes', {'lanes': [b, c]}, request='change', project=project['project_id'], version=1)
        assert changed['project']['lanes'] == [b, c]
    run(body)


async def shown_project_ids(env, lane_id):
    """The project id of one lane in the inventory frame, the lane list and lane show, and the frame's projects."""
    from work_lanes_projection import project_lane
    rows, index = await env.store.work_lane_snapshot()
    frame = build_frame(rows, {}, work_index=index)
    every, _ = await env.store.work_lane_snapshot(include_done=True)
    shown = await env.store.get_work_lane(lane_id)
    return ([p['project_id'] for p in frame['projects']],
            {lane.get('project_id') for lane in frame['lanes'] if lane['lane_id'] == lane_id},
            {row.get('project_id') for row in every if row['lane_id'] == lane_id},
            project_lane(shown['_projection_row'], None, '2026-01-02T00:00:00Z').get('project_id'))


def test_a_project_with_one_unfinished_lane_is_left_out_of_the_inventory():
    async def body(env):
        a, b = await two_lanes(env)
        old, = await seed_old_projects(env, ['Old'], [a, b])
        assert await shown_project_ids(env, a) == ([old], {old}, {old}, old)
        await set_work_state(env, b, 'done')
        assert await shown_project_ids(env, a) == ([], {None}, {None}, None)
    run(body)


def test_closing_a_lane_hides_its_project_and_reopening_brings_it_back():
    from test_work_lanes import seed_lane_work
    async def body(env):
        a, b = await two_lanes(env)
        project = (await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': [a, b]}))['project']
        pid = project['project_id']
        assert await shown_project_ids(env, a) == ([pid], {pid}, {pid}, pid)
        await seed_lane_work(env.store, b)
        version = (await env.store.get_work_lane(b))['lane']['version']
        closed = await env.op('set_state', {'to': 'done', 'outcome': 'Complete', 'reason': 'Work finished'}, lane=b, version=version)
        assert closed['lane']['work_state'] == 'done'
        assert await shown_project_ids(env, a) == ([], {None}, {None}, None)
        # The project's row is untouched; the reads say how many of its lanes are unfinished.
        assert (await project_read(env, 'list'))['projects'] == [{**project, 'open_lanes': 1}]
        shown = await project_read(env, 'show', project_id=pid)
        assert shown['project'] == {**project, 'open_lanes': 1} and shown['events_total'] == 1
        # It still owns its lanes and its title until it is removed.
        c, d = await two_lanes(env, 'other')
        with pytest.raises(VerbError, match='work_project_lane_conflict'):
            await op(env, 'create', {'title': 'Other', 'icon': 'key', 'lanes': [a, c]}, request='claim')
        with pytest.raises(ValueError, match='work_project_title_conflict'):
            await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': [c, d]}, request='title')
        await env.op('set_state', {'to': 'paused', 'parked': True, 'reason': 'More work'}, lane=b, version=closed['lane']['version'])
        assert await shown_project_ids(env, a) == ([pid], {pid}, {pid}, pid)
        assert (await project_read(env, 'list'))['projects'] == [{**project, 'open_lanes': 2}]
    run(body)


def test_project_reads_validate_requests_and_show_missing():
    from main import assemble_server, assemble_sessions
    from sessions import VerbError
    from work_lanes_projection import WorkLanesInventory
    async def body(env):
        sessions = assemble_sessions(env.store, tmux=None, local_host='fixture-root')
        server = assemble_server(store=env.store, sessions=sessions, local_host='fixture-root')
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
        auth = {'token_verified': True, 'stream_id': FD, 'session_generation': env.gen}
        for values in ({'after_created_at': 'a'}, {'limit': 0}, {'limit': True}, {'include_removed': 'yes'}):
            with pytest.raises(VerbError) as exc:
                await server.handlers['work_projects.list']({**values, '_auth_context': auth})
            assert exc.value.code == 'work_projects_list_invalid'
        with pytest.raises(VerbError) as exc:
            await server.handlers['work_projects.show']({'project_id': 'unknown', '_auth_context': auth})
        assert exc.value.code == 'work_project_not_found'
    run(body)


def test_frame_caps_out_of_view_projects_and_keeps_full_membership():
    async def body(env):
        for i in range(66):
            await env.adopt(key=f'request:cap-{i}', state='paused')
        rows, index = await env.store.work_lane_snapshot()
        ordered = [lane['lane_id'] for lane in build_frame(rows, {}, cap=66, work_index=index)['lanes']]
        beyond = await op(env, 'create', {'title': 'Beyond cap', 'icon': 'key', 'lanes': ordered[-2:]}, request='beyond')
        across = await op(env, 'create', {'title': 'Across cap', 'icon': 'key', 'lanes': [ordered[0], ordered[-3]]}, request='across')
        rows, index = await env.store.work_lane_snapshot()
        frame = build_frame(rows, {}, work_index=index)
        assert len(frame['lanes']) == 64 and frame['truncated']
        assert [(p['project_id'], p['lanes']) for p in frame['projects']] == [(across['project']['project_id'], [ordered[0], ordered[-3]])]
        # The second unfinished lane lies beyond this cap; the project is still shown, with the lane that fits.
        narrow = build_frame(rows, {}, cap=63, work_index=index)
        assert [p['lanes'] for p in narrow['projects']] == [[ordered[0]]]
        assert narrow['lanes'][0]['project_id'] == across['project']['project_id']
        assert {p['project_id'] for p in (await project_read(env, 'list'))['projects']} == {
            beyond['project']['project_id'], across['project']['project_id']}
    run(body)


def test_frame_mixes_assistants_without_crossing_them():
    async def body(env):
        lanes = await two_lanes(env)
        await op(env, 'create', {'title': 'First', 'icon': 'key', 'lanes': lanes})
        others = ['wl-' + 'e' * 24, 'wl-' + 'f' * 24]
        def seed(conn):
            row = dict(conn.execute('SELECT * FROM v2_assistant_composite_lanes WHERE lane_id=?', (lanes[0],)).fetchone())
            for lane_id in others:
                row.update(lane_id=lane_id, stream_id='other:assistant', adoption_key='request:' + lane_id)
                conn.execute('INSERT INTO v2_assistant_composite_lanes (' + ','.join(row) + ') VALUES (' + ','.join('?' for _ in row) + ')', tuple(row.values()))
            conn.execute('INSERT INTO v2_work_projects VALUES (?,?,?,?,?,?,?,?,NULL)', ('wp-' + 'f' * 24, 'other:assistant', 'Second', 'shield', json.dumps(others), 1, '9999', '9999'))
            conn.commit()
        await env.store.submit(seed)
        rows, index = await env.store.work_lane_snapshot()
        frame = build_frame(rows, {}, work_index=index)
        assert {p['title']: p['lanes'] for p in frame['projects']} == {'First': lanes, 'Second': others}
    run(body)


def test_stored_projects_and_empty_rows_fit_actual_frame_budgets():
    from server import _encode_frame
    async def body(env):
        for i in range(32):
            await op(env, 'create', {'title': f'Budget {i:02}', 'icon': 'briefcase',
                                     'lanes': await two_lanes(env, f'budget-{i}')}, request=f'budget-{i}')
        # Stored names from the old limit must still fit in the frame.
        def legacy(conn):
            conn.execute("UPDATE v2_work_projects SET title=? || substr(title, -2)", ('😀' * 58,))
            conn.commit()
        await env.store.submit(legacy)
        await seed_old_projects(env, [f'Empty {i}' for i in range(48)])
        rows, index = await env.store.work_lane_snapshot()
        for count, limit in ((16, 320 * 1024), (64, 1310720)):
            frame = build_frame(rows, {}, cap=count, work_index=index)
            assert len(frame['lanes']) == count and sum(len(p['lanes']) for p in frame['projects']) == count
            assert all(len(p['title']) == 60 and p['icon'] == 'briefcase' for p in frame['projects'])
            assert len(_encode_frame(frame).encode()) <= limit
        assert len((await project_read(env, 'list'))['projects']) == 80
    run(body)


def test_existing_database_gains_the_project_tables(tmp_path):
    """Open a database created by the frozen prior release, then write a project."""
    import os
    from pathlib import Path
    import subprocess
    import sys
    import tarfile
    repo = Path(__file__).resolve().parents[3]
    previous = tmp_path / 'prior'
    previous.mkdir()
    archive = subprocess.run(['git', '-C', str(repo), 'archive', '0ee4336a0825d08604c584b77b6b9875a551319a', 'services', 'pentacle-chat-core'], check=True, stdout=subprocess.PIPE).stdout
    import io
    with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
        tf.extractall(previous, filter='data')
    db = tmp_path / 'database' / 'state.db'
    db.parent.mkdir()
    old_service = previous / 'services' / 'chat-stream-v2'
    code = '''from test_work_lanes import run\nasync def body(env):\n    await env.adopt(key="request:prior", state="paused")\n    await env.adopt(key="request:second", state="paused")\nrun(body, DB)\n'''.replace('DB', repr(str(db)))
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(old_service), str(old_service / 'tests'), str(previous / 'services')])}
    subprocess.run([sys.executable, '-c', code], cwd=old_service, env=env, check=True, capture_output=True, timeout=30)
    async def body(env):
        rows, index = await env.store.work_lane_snapshot()
        assert len(rows) == 2 and len(build_frame(rows, {}, work_index=index)['lanes']) == 2
        result = await op(env, 'create', {'title': 'Upgraded', 'icon': 'key', 'lanes': [row['lane_id'] for row in rows]})
        assert result['project']['version'] == 1
    run(body, str(db))


def test_project_read_admission_matches_lane_reads(tmp_path):
    import asyncio
    from main import assemble_server
    from store import Store
    class Loopback:
        remote_address = ('127.0.0.1', 1234)
    async def body():
        no_store = assemble_server(store=None, sessions=None)
        for verb in ('list', 'show'):
            with pytest.raises(VerbError) as exc:
                await no_store.handlers['work_projects.' + verb]({})
            assert exc.value.code == 'work_lanes_unavailable'
        store = Store(str(tmp_path / 'admission.db')); store.start()
        try:
            no_store.store = store
            no_store.work_lanes = object()
            assert (await no_store.handlers['work_projects.list']({'_auth_context': {'operator_authenticated': True}}))['type'] == 'work_projects.list.ok'
            server = assemble_server(store=store, sessions=None)
            for verb in ('list', 'show'):
                handler = server.handlers['work_projects.' + verb]
                with pytest.raises(VerbError) as exc:
                    await handler({'_auth_context': {'operator_authenticated': True}})
                assert exc.value.code == 'work_lanes_unavailable'
            server.work_lanes = object()
            for verb in ('list', 'show'):
                handler = server.handlers['work_projects.' + verb]
                for auth in ({'dot_principal': True, 'token_verified': True}, {'scoped_principal': True, 'token_verified': True}, {}):
                    with pytest.raises(VerbError) as exc:
                        await handler({'_auth_context': auth})
                    assert exc.value.code == 'work_lanes_unauthorized'
                for msg in ({'_auth_context': {'operator_authenticated': True}},
                            {'_auth_context': {'token_verified': True}}, {'_client_websocket': Loopback()}):
                    if verb == 'show':
                        with pytest.raises(VerbError) as exc:
                            await handler({**msg, 'project_id': 'unknown'})
                        assert exc.value.code == 'work_project_not_found'
                    else:
                        assert (await handler(msg))['type'] == 'work_projects.list.ok'
        finally:
            store.stop()
    asyncio.run(body())


def test_project_store_calls_follow_the_feature_rules(tmp_path, caplog, monkeypatch):
    import asyncio
    import json as json_module
    import logging
    import time
    import store_call_diag
    from main import assemble_server
    from test_store_call_diag import lines
    caplog.set_level(logging.INFO, logger='chat_streamd_v2.store')
    async def body(env):
        created = await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': await two_lanes(env)})
        await project_read(env, 'list')
        await project_read(env, 'show', project_id=created['project']['project_id'])
        await env.store.submit(lambda conn: None)
        await env.store.read_feature(lambda conn: None)
        writer = {k: v for k, v in env.store.call_diag.ops.items() if k.startswith('WorkProjects.')}
        reader = {k: v for k, v in env.store._feature.diag.ops.items() if k.startswith('WorkProjects.')}
        assert sum(v[0] for v in writer.values()) == 1, writer
        assert sum(v[0] for v in reader.values()) == 2, reader
        assert all('transaction' in k for k in writer) and all('transaction' not in k for k in reader)
        env.store.call_diag._summarize(time.monotonic())
        env.store._feature.diag._summarize(time.monotonic())
        assert lines(caplog, 'store_call_top')[-1]['feature_groups']['work_projects']['calls'] == 1
        assert lines(caplog, 'store_read_top')[-1]['feature_groups']['work_projects']['calls'] == 2
        saved = store_call_diag.FEATURE_GROUPS
        monkeypatch.setattr(store_call_diag, 'FEATURE_GROUPS', tuple((name, ('WorkProjectTypo.',) if name == 'work_projects' else prefixes) for name, prefixes in saved))
        diag = store_call_diag.StoreCallDiag()
        for name in writer:
            diag.record(name, False, None, 0, 0, 0.01)
        diag._summarize(1)
        with pytest.raises(AssertionError):
            assert lines(caplog, 'store_call_top')[-1]['feature_groups']['work_projects']['calls'] == 1
        monkeypatch.setattr(store_call_diag, 'FEATURE_GROUPS', saved)
    run(body, str(tmp_path / 'diag.db'))


def test_project_reads_run_outside_the_actor_lock(tmp_path, monkeypatch):
    import asyncio
    import functools
    import threading
    from front_desk_ingress_replay import harness, ASSISTANT as CHAT, DESK, HOST
    async def body():
        async with harness(tmp_path) as h:
            server, store = h['server'], h['store']
            server.work_lanes = object()
            await store.update_session(HOST, 'peer', spec_ids=['spec_fixture__ingress'], assigned_spec_id='spec_fixture__ingress')
            await h['sessions'].refresh()
            created = await h['dispatch']({'type': 'assistant.operation', 'request_id': 'project-lock-create',
                'composite_stream_id': CHAT, 'dispatch_id': 'none', 'operation': 'work_project.create',
                'payload': {'title': 'Project', 'icon': 'key', 'lanes': await seed_harness_lanes(store, CHAT)}}, 'desk')
            assert created['type'] == 'assistant.operation.ok', created
            pid = created['project']['project_id']
            actor = (DESK, h['generation'])
            original_read = store.read_feature
            original_write = store.apply_work_lane_operation
            held = []
            async def observed_write(**kwargs):
                held.append(server.host_transfer.actor_lock(actor).locked())
                return await original_write(**kwargs)
            monkeypatch.setattr(store, 'apply_work_lane_operation', observed_write)
            for index, verb in enumerate(('list', 'show')):
                entered, release = threading.Event(), threading.Event()
                async def parked(fn, **kwargs):
                    if fn.__qualname__.startswith('WorkProjects.'):
                        @functools.wraps(fn)
                        def blocked(conn):
                            entered.set()
                            assert release.wait(5), 'reader was not released'
                            return fn(conn)
                        return await original_read(blocked, **kwargs)
                    return await original_read(fn, **kwargs)
                monkeypatch.setattr(store, 'read_feature', parked)
                request = {'type': 'work_projects.' + verb, 'request_id': 'read-' + verb,
                           **({'project_id': pid} if verb == 'show' else {})}
                task = asyncio.create_task(h['dispatch'](request, 'desk'))
                try:
                    assert await asyncio.to_thread(entered.wait, 3)
                    send = await asyncio.wait_for(h['dispatch']({'type': 'send', 'to_stream_id': DESK,
                        'request_id': 'send-' + verb, 'text': 'Synthetic progress'}, 'desk'), 3)
                    assert send['type'] == 'send.result' and send.get('confirmation_status') == 'confirmed' and send.get('action_committed') is True, send
                    written = await asyncio.wait_for(h['dispatch']({'type': 'assistant.operation',
                        'request_id': 'write-' + verb, 'composite_stream_id': CHAT, 'dispatch_id': 'none',
                        'operation': 'work_project.set_text', 'project_id': pid,
                        'expected_project_version': index + 1, 'payload': {'title': 'Update ' + verb}}, 'desk'), 3)
                    assert written['type'] == 'assistant.operation.ok', written
                    assert held[-1] is True
                finally:
                    release.set()
                reply = await asyncio.wait_for(task, 5)
                assert reply['type'] == 'work_projects.' + verb + '.ok', reply
                monkeypatch.setattr(store, 'read_feature', original_read)
    asyncio.run(body())


@pytest.mark.parametrize('verb', ['list', 'show'])
def test_project_read_refuses_a_seat_that_lost_authority_before_the_reply(tmp_path, monkeypatch, verb):
    import asyncio
    import functools
    import threading
    from front_desk_ingress_replay import harness, ASSISTANT as CHAT, HOST
    async def body():
        async with harness(tmp_path) as h:
            server, store = h['server'], h['store']
            server.work_lanes = object()
            created = await h['dispatch']({'type': 'assistant.operation', 'request_id': 'project-retire-create',
                'composite_stream_id': CHAT, 'dispatch_id': 'none', 'operation': 'work_project.create',
                'payload': {'title': 'Project', 'icon': 'key', 'lanes': await seed_harness_lanes(store, CHAT)}}, 'desk')
            assert created['type'] == 'assistant.operation.ok', created
            entered, release = threading.Event(), threading.Event()
            original = store.read_feature
            async def parked(fn, **kwargs):
                if fn.__qualname__.startswith('WorkProjects.'):
                    @functools.wraps(fn)
                    def blocked(conn):
                        entered.set()
                        assert release.wait(5), 'reader was not released'
                        return fn(conn)
                    return await original(blocked, **kwargs)
                return await original(fn, **kwargs)
            monkeypatch.setattr(store, 'read_feature', parked)
            msg = {'type': 'work_projects.' + verb, 'request_id': 'retired-read',
                   **({'project_id': created['project']['project_id']} if verb == 'show' else {})}
            task = asyncio.create_task(h['dispatch'](msg, 'peer'))
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                peer = HOST + ':peer'
                generation = h['sessions'].get(peer)['session_generation']
                def retire(conn):
                    conn.execute('INSERT INTO v2_host_transfer_retirements VALUES (?,?,?,?)', (peer, generation, 'fixture', 1.0))
                    conn.commit()
                await store.submit(retire)
            finally:
                release.set()
            reply = await asyncio.wait_for(task, 5)
            assert reply['type'] == 'work_projects.' + verb + '.error', reply
            assert reply['error_code'] == 'authority_retired'
            assert 'project' not in reply and 'projects' not in reply
    asyncio.run(body())


@pytest.mark.parametrize('verb', ['list', 'show'])
def test_project_read_timeout_returns_internal_error(tmp_path, monkeypatch, verb):
    import asyncio
    from front_desk_ingress_replay import harness
    from store import FeatureReadTimeout
    async def body():
        async with harness(tmp_path) as h:
            h['server'].work_lanes = object()
            async def timeout(*args, **kwargs):
                raise FeatureReadTimeout('fixture deadline')
            monkeypatch.setattr(h['store'], 'read_feature', timeout)
            reply = await h['dispatch']({'type': 'work_projects.' + verb, 'request_id': 'timeout',
                                         'project_id': 'wp-fixture'}, 'peer')
            assert reply['type'] == 'work_projects.' + verb + '.error'
            assert reply['error_code'] == 'internal_error' and 'project' not in reply and 'projects' not in reply
    asyncio.run(body())


def test_project_title_limit_on_create():
    async def body(env):
        lanes = await two_lanes(env)
        for size in (21, 61):
            with pytest.raises(ValueError, match='shorter project name.*20'):
                await op(env, 'create', {'title': 'a' * size, 'icon': 'key', 'lanes': lanes})
    run(body)


def test_project_title_limit_on_rename_preserves_existing_names():
    async def body(env):
        old = 'A project with a long name'
        pid, = await seed_old_projects(env, [old], await two_lanes(env))
        for version, payload in enumerate([{'icon': 'cube'}, {'title': old, 'icon': 'key'}], 1):
            saved = await op(env, 'set_text', payload, request=f'keep-{version}', project=pid, version=version)
            assert saved['project']['title'] == old
        with pytest.raises(ValueError, match='shorter project name.*20'):
            await op(env, 'set_text', {'title': 'a' * 21}, request='bad', project=pid, version=3)
        result = await op(env, 'set_text', {'title': 'b' * 20}, request='good', project=pid, version=3)
        assert result['project']['title'] == 'b' * 20
        with pytest.raises(ValueError, match='shorter project name'):
            await op(env, 'set_text', {'title': old}, request='restore', project=pid, version=4)
    run(body)
