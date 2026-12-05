import json
from test_work_lanes import FD, run
from test_assistant_prose_mirror import ASSISTANT
from work_lanes_projection import build_frame

async def op(env, operation, payload, *, request='project-request', project=None, version=None):
    msg = {'type': 'assistant.operation', 'request_id': request, 'composite_stream_id': ASSISTANT,
           'dispatch_id': 'none', 'operation': 'work_project.' + operation, 'payload': payload,
           '_auth_context': {'token_verified': True, 'stream_id': FD, 'session_generation': env.gen}}
    if project is not None:
        msg.update(project_id=project, expected_project_version=version)
    return await env.composite.operation(msg, actor_stream_id=FD)

def test_create_assigns_a_stable_id_and_version_one():
    async def body(env):
        lane = (await env.adopt(state='paused'))['lane']
        payload = {'title': '  Product  ', 'icon': 'pentacle', 'lanes': [lane['lane_id']]}
        project = (await op(env, 'create', payload))['project']
        assert project['project_id'].startswith('wp-') and len(project['project_id']) == 27
        assert (project['title'], project['version'], project['lanes']) == ('Product', 1, [lane['lane_id']])
        assert (await env.store.list_work_projects())['projects'] == [project]
        assert (await env.store.show_work_project(project['project_id']))['events_total'] == 1
        rows, index = await env.store.work_lane_snapshot()
        frame = build_frame(rows, {}, work_index=index)
        assert frame['lanes'][0]['project_id'] == project['project_id']
        assert frame['projects'][0]['lanes'] == [lane['lane_id']]
        renamed = await op(env, 'set_text', {'title': 'Renamed'}, request='rename', project=project['project_id'], version=1)
        assert renamed['project']['version'] == 2 and renamed['project']['icon'] == 'pentacle'
        for invalid_icon in (None, 'unknown'):
            with __import__('pytest').raises(ValueError, match='work_project_icon_invalid'):
                await op(env, 'set_text', {'icon': invalid_icon}, request='bad-icon', project=project['project_id'], version=2)
        reicon = await op(env, 'set_text', {'icon': 'shield'}, request='icon', project=project['project_id'], version=2)
        assert reicon['project']['project_id'] == project['project_id'] and reicon['project']['version'] == 3
        retry = await op(env, 'create', payload)
        assert retry['duplicate'] and retry['project']['title'] == 'Renamed'
        removed = await op(env, 'remove', {}, request='remove', project=project['project_id'], version=3)
        assert removed['project']['removed_at'] and removed['project']['lanes'] == []
        assert (await op(env, 'remove', {}, request='remove', project=project['project_id'], version=3))['duplicate']
        assert not (await env.store.list_work_projects())['projects']
        with __import__('pytest').raises(ValueError, match='work_project_not_found'):
            await op(env, 'set_text', {'title': 'Too late'}, request='after-remove', project=project['project_id'], version=4)
        with __import__('pytest').raises(ValueError, match='work_project_idempotency_conflict'):
            await op(env, 'create', {'title': 'Different', 'icon': 'key'})
    run(body)

def test_project_reads_are_bounded_and_paged():
    async def body(env):
        for i in range(201):
            await op(env, 'create', {'title': f'Product {i}', 'icon': 'pentacle'}, request=f'create-{i:03}')
        first = await env.store.list_work_projects()
        assert len(first['projects']) == 200 and first['next_after_project_id']
        second = await env.store.list_work_projects(after_created_at=first['next_after_created_at'], after_project_id=first['next_after_project_id'])
        assert len(second['projects']) == 1 and second['next_after_project_id'] is None
        pid = first['projects'][0]['project_id']
        def seed(conn):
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
        shown = await env.store.show_work_project(pid)
        assert shown['events_total'] == 151 and len(shown['events']) == 100
        assert all(len(event['event_id']) == 200 and len(event['payload']['lanes']) == 64 for event in shown['events'])
        assert [event['created_at'] for event in shown['events']] == sorted(event['created_at'] for event in shown['events'])
        assert len(json.dumps({'project': shown['project'], 'events': shown['events']}, ensure_ascii=False).encode()) < 4194304
    run(body)


def test_titles_icons_membership_and_version_rules():
    import pytest
    async def body(env):
        lane = (await env.adopt(state='paused'))['lane']
        other = (await env.adopt(key='request:other', state='paused'))['lane']
        first = (await op(env, 'create', {'title': 'straße', 'icon': 'shield', 'lanes': [lane['lane_id']]}, request='one'))['project']
        for title in ('STRASSE',):
            with pytest.raises(ValueError, match='work_project_title_conflict'):
                await op(env, 'create', {'title': title, 'icon': 'key'}, request='conflict')
        for title in ('', 'x' * 61, 'bad\x01title'):
            with pytest.raises(ValueError, match='work_project_title_invalid'):
                await op(env, 'create', {'title': title, 'icon': 'key'}, request='bad-title')
        with pytest.raises(ValueError, match='work_project_icon_invalid'):
            await op(env, 'create', {'title': 'Another'}, request='missing-icon')
        for icon in (None, 'unknown'):
            with pytest.raises(ValueError, match='work_project_icon_invalid'):
                await op(env, 'create', {'title': 'Another', 'icon': icon}, request='bad-icon')
        with pytest.raises(ValueError, match='work_project_lane_conflict'):
            await op(env, 'create', {'title': 'Another', 'icon': 'key', 'lanes': [lane['lane_id']]}, request='conflict-lane')
        with pytest.raises(ValueError, match='work_project_lane_not_found'):
            await op(env, 'create', {'title': 'Another', 'icon': 'key', 'lanes': ['unknown']}, request='unknown-lane')
        for lanes in ([other['lane_id']] * 2, 'wrong', ['x'] * 65):
            with pytest.raises(ValueError, match='work_project_payload_invalid'):
                await op(env, 'set_lanes', {'lanes': lanes}, request='bad-lanes', project=first['project_id'], version=1)
        with pytest.raises(ValueError, match='work_project_version_conflict'):
            await op(env, 'set_lanes', {'lanes': []}, request='stale', project=first['project_id'], version=0)
        updated = await op(env, 'set_lanes', {'lanes': [other['lane_id'], lane['lane_id']]}, request='ordered', project=first['project_id'], version=1)
        assert updated['project']['lanes'] == [other['lane_id'], lane['lane_id']]
        rows, index = await env.store.work_lane_snapshot()
        frame = build_frame(rows, {}, work_index=index)
        assert frame['projects'][0]['lanes'] == [other['lane_id'], lane['lane_id']]
        with pytest.raises(ValueError, match='work_project_idempotency_conflict'):
            await op(env, 'set_lanes', {'lanes': []}, request='ordered', project=first['project_id'], version=1)
        await op(env, 'set_lanes', {'lanes': []}, request='empty', project=first['project_id'], version=2)
        assert build_frame(*(await env.store.work_lane_snapshot())[:1], {})['projects'] == []
    run(body)


def test_project_write_fault_leaves_nothing_behind():
    import pytest
    async def body(env):
        def fault(stage):
            raise RuntimeError(stage)
        env.store._work_project_fault = fault
        with pytest.raises(RuntimeError):
            await op(env, 'create', {'title': 'Failure', 'icon': 'key'})
        env.store._work_project_fault = None
        assert (await env.store.list_work_projects())['projects'] == []
    run(body)


def test_project_fields_are_admitted_only_where_they_belong():
    import pytest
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
    import pytest
    async def body(env):
        result = await op(env, 'create', {'title': 'Product', 'icon': 'key'})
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
        lane = (await env.adopt(state='paused'))['lane']
        before = await env.store.get_work_lane(lane['lane_id'])
        created = await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': [lane['lane_id']]})
        pid = created['project']['project_id']
        await op(env, 'set_text', {'title': 'Changed'}, request='text', project=pid, version=1)
        await op(env, 'set_lanes', {'lanes': []}, request='lanes', project=pid, version=2)
        await op(env, 'remove', {}, request='remove', project=pid, version=3)
        after = await env.store.get_work_lane(lane['lane_id'])
        assert before['lane'] == after['lane'] and before['events'] == after['events']
    run(body)


def test_text_that_cannot_be_encoded_fails_and_writes_nothing(monkeypatch):
    import pytest
    import store_assistant_binding
    async def body(env):
        original = store_assistant_binding._binding_conn
        def should_not_read(*args, **kwargs):
            raise AssertionError('actor lookup reached before digest')
        monkeypatch.setattr(store_assistant_binding, '_binding_conn', should_not_read)
        with pytest.raises(UnicodeEncodeError):
            await op(env, 'create', {'title': '\ud800', 'icon': 'key'})
        monkeypatch.setattr(store_assistant_binding, '_binding_conn', original)
        assert (await env.store.list_work_projects())['projects'] == []
        created = await op(env, 'create', {'title': '😀' * 60, 'icon': 'key'}, request='astral')
        assert created['project']['title'] == '😀' * 60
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
        lane = (await env.adopt(state='paused'))['lane']
        sessions = assemble_sessions(env.store, tmux=None, local_host='fixture-root')
        await sessions.refresh()
        server = assemble_server(port=0, store=env.store, sessions=sessions, local_host='fixture-root')
        server.assistant_composite = env.composite
        server.work_lanes = WorkLanesInventory(env.store, sessions, server.broadcast)
        try:
            port = await server.bind()
            result = await cli_call(port, tmp_path, 'create', '--title', 'Product', '--icon', 'key', '--lane', lane['lane_id'], '--request-id', 'create', command='work-project')
            project_id = result['project']['project_id']
            listed = await cli_call(port, tmp_path, 'list', '--json', command='work-project')
            assert listed['projects'][0]['project_id'] == project_id
            shown = await cli_call(port, tmp_path, 'show', project_id, '--json', command='work-project')
            assert shown['project']['lanes'] == [lane['lane_id']]
            lane_list = await cli_call(port, tmp_path, 'list', '--json')
            lane_show = await cli_call(port, tmp_path, 'show', lane['lane_id'], '--json')
            assert lane_list['lanes'][0]['project_id'] == project_id
            assert lane_show['projection']['project_id'] == project_id
        finally:
            await server.close()
    run(body, str(tmp_path / 'projects.db'))


def test_event_records_accepted_values_and_replay_after_removal():
    async def body(env):
        payload = {'title': ' ' * 2000 + 'A' + ' ' * 2000 + 'Product' + ' ' * 2000, 'icon': 'key'}
        created = await op(env, 'create', payload)
        pid = created['project']['project_id']
        assert created['event']['payload']['title'] == 'A Product'
        edited = await op(env, 'set_text', {'title': 'New'}, request='edit', project=pid, version=1)
        await op(env, 'remove', {}, request='remove', project=pid, version=2)
        replay = await op(env, 'set_text', {'title': 'New'}, request='edit', project=pid, version=1)
        assert replay['duplicate'] and replay['event'] == edited['event'] and replay['project']['removed_at']
        assert (await env.store.show_work_project(pid))['events_total'] == 3
        assert (await op(env, 'create', payload))['duplicate']
    run(body)


def test_empty_projects_never_appear_in_frame():
    async def body(env):
        lane = (await env.adopt(state='paused'))['lane']
        rows, index = await env.store.work_lane_snapshot()
        original = build_frame(rows, {}, work_index=index)
        for i in range(48):
            await op(env, 'create', {'title': f'Empty {i}', 'icon': 'key'}, request=f'empty-{i}')
        rows, index = await env.store.work_lane_snapshot()
        frame = build_frame(rows, {}, work_index=index)
        assert frame['projects'] == [] and frame['lanes'] == original['lanes']
        assert len((await env.store.list_work_projects())['projects']) == 48
    run(body)


def test_project_frame_omits_done_and_out_of_cap_lanes():
    async def body(env):
        lane = (await env.adopt(state='paused'))['lane']
        created = await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': [lane['lane_id']]})
        rows, index = await env.store.work_lane_snapshot()
        assert build_frame(rows, {}, cap=0, work_index=index)['projects'] == []
        def finish(conn):
            conn.execute("UPDATE v2_assistant_composite_lanes SET work_state='done' WHERE lane_id=?", (lane['lane_id'],))
            conn.commit()
        await env.store.submit(finish)
        rows, index = await env.store.work_lane_snapshot(include_done=True)
        assert build_frame(rows, {}, work_index=index)['projects'] == []
        assert (await env.store.list_work_projects())['projects'][0]['project_id'] == created['project']['project_id']
    run(body)


def test_frame_rebuilds_after_project_writes_and_sends_only_changes(tmp_path):
    import asyncio
    from websockets.asyncio.client import connect
    from main import assemble_server, assemble_sessions
    from work_lanes_projection import WorkLanesInventory
    async def body(env):
        lane = (await env.adopt(state='paused'))['lane']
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
                created = await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': [lane['lane_id']]})
                await asyncio.wait_for(inv._task, 5)
                frame = await asyncio.wait_for(next_inventory(), 5)
                assert frame['projects'][0]['project_id'] == created['project']['project_id']
                empty = await op(env, 'create', {'title': 'Empty', 'icon': 'key'}, request='empty')
                await asyncio.wait_for(inv._task, 5)
                await op(env, 'set_text', {'title': 'Still empty'}, request='empty-edit', project=empty['project']['project_id'], version=1)
                await asyncio.wait_for(inv._task, 5)
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(next_inventory(), 0.1)
                await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': [lane['lane_id']]})
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(next_inventory(), 0.1)
        finally:
            await inv.stop()
            await server.close()
    import pytest
    run(body, str(tmp_path / 'project-frame.db'))


def test_title_whitespace_casefold_and_removed_title_reuse():
    import pytest
    async def body(env):
        first = (await op(env, 'create', {'title': 'J3', 'icon': 'shield'}, request='one'))['project']
        with pytest.raises(ValueError, match='work_project_title_conflict'):
            await op(env, 'create', {'title': 'J 3', 'icon': 'key'}, request='two')
        def other_assistant(conn):
            from store_work_projects import _title_unique
            _title_unique(conn, 'J 3', 'other:assistant', None)
        await env.store.submit(other_assistant)
        renamed = await op(env, 'set_text', {'title': ' j 3 '}, request='rename', project=first['project_id'], version=1)
        assert renamed['project']['project_id'] == first['project_id'] and renamed['project']['title'] == 'j 3'
        await op(env, 'remove', {}, request='remove', project=first['project_id'], version=2)
        second = (await op(env, 'create', {'title': 'J3', 'icon': 'key'}, request='two'))['project']
        assert second['project_id'] != first['project_id']
        assert len((await env.store.list_work_projects(include_removed=True))['projects']) == 2
        assert (await env.store.show_work_project(first['project_id']))['project']['removed_at']
    run(body)


def test_lane_can_move_after_removal_or_replacement():
    import pytest
    async def body(env):
        lane = (await env.adopt(state='paused'))['lane']
        first = (await op(env, 'create', {'title': 'One', 'icon': 'key', 'lanes': [lane['lane_id']]}, request='one'))['project']
        second = (await op(env, 'create', {'title': 'Two', 'icon': 'shield'}, request='two'))['project']
        with pytest.raises(ValueError, match='work_project_lane_conflict') as exc:
            await op(env, 'set_lanes', {'lanes': [lane['lane_id']]}, request='claim', project=second['project_id'], version=1)
        assert first['project_id'] in str(exc.value)
        await op(env, 'set_lanes', {'lanes': []}, request='free', project=first['project_id'], version=1)
        moved = await op(env, 'set_lanes', {'lanes': [lane['lane_id']]}, request='claim', project=second['project_id'], version=1)
        assert moved['project']['lanes'] == [lane['lane_id']]
        await op(env, 'remove', {}, request='remove', project=second['project_id'], version=2)
        moved_back = await op(env, 'set_lanes', {'lanes': [lane['lane_id']]}, request='back', project=first['project_id'], version=2)
        assert moved_back['project']['lanes'] == [lane['lane_id']]
    run(body)


def test_done_lane_is_accepted_and_routing_or_foreign_lanes_are_refused():
    import pytest
    from test_work_lanes import seed_legacy_done
    async def body(env):
        lane = (await env.adopt(state='paused'))['lane']
        from test_work_lanes_adoption import _admit_routing_lane
        await _admit_routing_lane(env, 'routing-only', 'Routing', 'request')
        with pytest.raises(ValueError, match='work_project_lane_not_found'):
            await op(env, 'create', {'title': 'Routing', 'icon': 'key', 'lanes': ['routing-only']}, request='routing')
        await seed_legacy_done(env, lane)
        created = await op(env, 'create', {'title': 'Product', 'icon': 'key', 'lanes': [lane['lane_id']]})
        assert created['project']['lanes'] == [lane['lane_id']]
        def foreign(conn):
            from store_work_projects import _lanes
            with pytest.raises(ValueError, match='work_project_lane_not_found'):
                _lanes(conn, [lane['lane_id']], 'other:assistant', None)
        await env.store.submit(foreign)
    run(body)


def test_project_reads_validate_requests_and_show_missing():
    import pytest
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
                await server._on_work_projects_list({**values, '_auth_context': auth})
            assert exc.value.code == 'work_projects_list_invalid'
        with pytest.raises(VerbError) as exc:
            await server._on_work_projects_show({'project_id': 'unknown', '_auth_context': auth})
        assert exc.value.code == 'work_project_not_found'
    run(body)


def test_frame_caps_out_of_view_projects_and_keeps_full_membership():
    async def body(env):
        lanes = [(await env.adopt(key=f'request:cap-{i}', state='paused'))['lane'] for i in range(65)]
        rows, index = await env.store.work_lane_snapshot()
        ordered = build_frame(rows, {}, cap=65, work_index=index)['lanes']
        omitted = ordered[-1]['lane_id']
        created = await op(env, 'create', {'title': 'Beyond cap', 'icon': 'key', 'lanes': [omitted]})
        rows, index = await env.store.work_lane_snapshot()
        frame = build_frame(rows, {}, work_index=index)
        assert len(frame['lanes']) == 64 and frame['truncated'] and frame['projects'] == []
        assert (await env.store.list_work_projects())['projects'][0]['project_id'] == created['project']['project_id']
    run(body)


def test_frame_mixes_assistants_without_crossing_them():
    async def body(env):
        lane = (await env.adopt(state='paused'))['lane']
        await op(env, 'create', {'title': 'First', 'icon': 'key', 'lanes': [lane['lane_id']]})
        def seed(conn):
            from store_work_projects import project_rows_conn
            row = dict(conn.execute('SELECT * FROM v2_assistant_composite_lanes WHERE lane_id=?', (lane['lane_id'],)).fetchone())
            row['lane_id'] = 'wl-' + 'f' * 24
            row['stream_id'] = 'other:assistant'
            row['adoption_key'] = 'request:other-assistant'
            columns = list(row)
            conn.execute('INSERT INTO v2_assistant_composite_lanes (' + ','.join(columns) + ') VALUES (' + ','.join('?' for _ in columns) + ')', tuple(row.values()))
            conn.execute('INSERT INTO v2_work_projects VALUES (?,?,?,?,?,?,?,?,NULL)', ('wp-' + 'f' * 24, 'other:assistant', 'Second', 'shield', json.dumps([row['lane_id']]), 1, '9999', '9999'))
            conn.commit()
        await env.store.submit(seed)
        rows, index = await env.store.work_lane_snapshot()
        frame = build_frame(rows, {}, work_index=index)
        assert len(frame['projects']) == 2
        assert {p['title']: p['lanes'] for p in frame['projects']} == {'First': [lane['lane_id']], 'Second': ['wl-' + 'f' * 24]}
    run(body)


def test_stored_projects_and_empty_rows_fit_actual_frame_budgets():
    from server import _encode_frame
    async def body(env):
        for i in range(64):
            lane = (await env.adopt(key=f'request:budget-{i}', state='paused'))['lane']
            await op(env, 'create', {'title': '😀' * 58 + f'{i:02}', 'icon': 'briefcase', 'lanes': [lane['lane_id']]}, request=f'budget-{i}')
        for i in range(48):
            await op(env, 'create', {'title': f'Empty {i}', 'icon': 'key'}, request=f'empty-{i}')
        rows, index = await env.store.work_lane_snapshot()
        for count, limit in ((16, 320 * 1024), (64, 1310720)):
            frame = build_frame(rows, {}, cap=count, work_index=index)
            assert len(frame['lanes']) == len(frame['projects']) == count
            assert all(len(p['title']) == 60 and p['icon'] == 'briefcase' for p in frame['projects'])
            assert len(_encode_frame(frame).encode()) <= limit
        assert len((await env.store.list_work_projects())['projects']) == 112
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
    code = '''from test_work_lanes import run\nasync def body(env):\n    await env.adopt(key="request:prior", state="paused")\nrun(body, DB)\n'''.replace('DB', repr(str(db)))
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(old_service), str(old_service / 'tests'), str(previous / 'services')])}
    subprocess.run([sys.executable, '-c', code], cwd=old_service, env=env, check=True, capture_output=True, timeout=30)
    async def body(env):
        rows, index = await env.store.work_lane_snapshot()
        assert len(rows) == 1 and len(build_frame(rows, {}, work_index=index)['lanes']) == 1
        result = await op(env, 'create', {'title': 'Upgraded', 'icon': 'key', 'lanes': [rows[0]['lane_id']]})
        assert result['project']['version'] == 1
    run(body, str(db))
