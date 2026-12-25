"""Versioned project records alongside work lanes."""
from __future__ import annotations

import json
from typing import Any

from _shared.lane_icons import require_icon
from _shared.work_goals import derive_lane_id
from store_routing import _assistant_actor_conn
from work_lane_members import validate_title


def ensure_work_project_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS v2_work_projects (
        project_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL, title TEXT NOT NULL,
        icon TEXT NOT NULL, lanes_json TEXT NOT NULL, version INTEGER NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, removed_at TEXT)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS v2_work_project_events (
        event_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, stream_id TEXT NOT NULL,
        operation TEXT NOT NULL, actor_stream_id TEXT, actor_generation TEXT,
        expected_project_version INTEGER, payload_json TEXT NOT NULL,
        payload_digest TEXT NOT NULL, created_at TEXT NOT NULL)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_v2_work_project_events_project ON v2_work_project_events(project_id, created_at)')


def _row(row):
    if row is None:
        return None
    result = dict(row)
    result['lanes'] = json.loads(result.pop('lanes_json'))
    return result


def _event(row):
    result = {key: row[key] for key in ('event_id', 'operation', 'actor_stream_id', 'expected_project_version', 'created_at')}
    result['payload'] = json.loads(row['payload_json'])
    return result


def project_rows_conn(conn, include_removed=False):
    return [_row(row) for row in conn.execute(
        'SELECT * FROM v2_work_projects ' + ('' if include_removed else 'WHERE removed_at IS NULL ') +
        'ORDER BY created_at, project_id')]


PROJECT_MIN_OPEN_LANES = 2


def counted_projects_conn(conn, include_removed=False):
    """Project rows with ``open_lanes``: how many of their lanes are not finished. A parked lane counts."""
    unfinished = {row[0] for row in conn.execute(
        "SELECT lane_id FROM v2_assistant_composite_lanes WHERE work_state IS NOT NULL AND work_state!='done'")}
    return [{**project, 'open_lanes': sum(lane_id in unfinished for lane_id in project['lanes'])}
            for project in project_rows_conn(conn, include_removed)]


def shown_projects_conn(conn):
    """The one rule for showing a project. A hidden project's lanes are sent as lanes that stand alone."""
    return [project for project in counted_projects_conn(conn) if project['open_lanes'] >= PROJECT_MIN_OPEN_LANES]


def _title(value):
    if not isinstance(value, str):
        raise ValueError('work_project_title_invalid')
    value = ' '.join(value.split())
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError('work_project_title_invalid')
    try:
        if not 1 <= len(value) <= 60:
            raise ValueError()
        validate_title(value)
    except ValueError:
        raise ValueError('work_project_title_invalid') from None
    return value


def _icon(value, title):
    return require_icon(value, title, code='work_project_icon_invalid')


class WorkProjectLaneConflict(ValueError):
    code = "work_project_lane_conflict"

    def __init__(self, project_id):
        self.project_id = project_id
        super().__init__(f"{self.code}: {project_id}")


class WorkProjectNeedsTwoLanes(ValueError):
    code = "work_project_needs_two_lanes"

    def __init__(self):
        super().__init__("A project needs at least two lanes that are not finished. A parked lane counts. "
                         "One lane stands alone, without a project.")


def _lanes(conn, value, stream_id, project_id):
    if (not isinstance(value, list) or len(value) > 64 or
            any(not isinstance(item, str) for item in value) or len(set(value)) != len(value)):
        raise ValueError('work_project_payload_invalid')
    unfinished = 0
    for lane_id in value:
        lane = conn.execute('SELECT stream_id, work_state FROM v2_assistant_composite_lanes WHERE lane_id=?', (lane_id,)).fetchone()
        if lane is None or lane['stream_id'] != stream_id or lane['work_state'] is None:
            raise ValueError('work_project_lane_not_found')
        unfinished += lane['work_state'] != 'done'
    wanted = set(value)
    for project in project_rows_conn(conn):
        if project['project_id'] != project_id and wanted.intersection(project['lanes']):
            raise WorkProjectLaneConflict(project['project_id'])
    if unfinished < PROJECT_MIN_OPEN_LANES:
        raise WorkProjectNeedsTwoLanes()
    return list(value)


def _title_unique(conn, title, stream_id, project_id):
    key = ''.join(title.split()).casefold()
    if any(row['project_id'] != project_id and row['stream_id'] == stream_id and
           ''.join(row['title'].split()).casefold() == key for row in project_rows_conn(conn)):
        raise ValueError('work_project_title_conflict')


class WorkProjects:
    def __init__(self, server, admit):
        self.server, self.admit = server, admit

    def wire_handlers(self):
        return {'work_projects.list': self.on_list, 'work_projects.show': self.on_show}

    @staticmethod
    def transaction(*, stream_id, request_id, operation, project_id,
                    expected_project_version, payload, actor_stream_id,
                    actor_generation, binding_name, env_binding, fault=None):
        from store_work_lanes import _canonical, _digest, _now
        from store_assistant_binding import _binding_conn
        if (operation not in {'create', 'set_text', 'set_lanes', 'remove'} or
                not isinstance(request_id, str) or not 1 <= len(request_id) <= 200 or
                not isinstance(payload, dict) or
                (operation != 'create' and (not isinstance(project_id, str) or
                 isinstance(expected_project_version, bool) or not isinstance(expected_project_version, int)))):
            raise ValueError('work_project_operation_invalid')
        digest = _digest({'stream_id': stream_id, 'operation': operation, 'project_id': project_id,
                          'expected_project_version': expected_project_version, 'payload': payload,
                          'actor_stream_id': actor_stream_id})
        def apply(conn):
            conn.execute('BEGIN IMMEDIATE')
            try:
                binding = _binding_conn(conn, env_binding or {}, name=binding_name, include_target=False)
                if (not actor_stream_id or not actor_generation or binding.get('stream_id') != actor_stream_id or
                        binding.get('generation') != actor_generation):
                    raise ValueError('work_project_actor_unverified')
                try:
                    _assistant_actor_conn(conn, actor_stream_id, actor_generation)
                except ValueError:
                    raise ValueError('work_project_actor_unverified') from None
                prior = conn.execute('SELECT * FROM v2_work_project_events WHERE event_id=?', (request_id,)).fetchone()
                if prior:
                    if prior['payload_digest'] != digest:
                        raise ValueError('work_project_idempotency_conflict')
                    project = _row(conn.execute('SELECT * FROM v2_work_projects WHERE project_id=?', (prior['project_id'],)).fetchone())
                    result = {'duplicate': True, 'event': _event(prior), 'project': project}
                    conn.commit()
                    return result
                pid = 'wp-' + derive_lane_id(stream_id, request_id)[3:] if operation == 'create' else project_id
                project = _row(conn.execute('SELECT * FROM v2_work_projects WHERE project_id=?', (pid,)).fetchone())
                if operation != 'create':
                    if not project or project['stream_id'] != stream_id or project['removed_at'] is not None:
                        raise ValueError('work_project_not_found')
                    if project['version'] != expected_project_version:
                        raise ValueError('work_project_version_conflict')
                stamp = _now()
                if operation == 'create':
                    if set(payload) - {'title', 'icon', 'lanes'} or 'title' not in payload:
                        raise ValueError('work_project_payload_invalid')
                    title = _title(payload['title']); icon = _icon(payload.get('icon'), title)
                    lanes = _lanes(conn, payload.get('lanes', []), stream_id, pid)
                    _title_unique(conn, title, stream_id, pid)
                    accepted = {'title': title, 'icon': icon, 'lanes': lanes}
                    conn.execute('INSERT INTO v2_work_projects VALUES (?,?,?,?,?,?,?,?,NULL)',
                                 (pid, stream_id, title, icon, _canonical(lanes), 1, stamp, stamp))
                else:
                    if operation == 'set_text':
                        if not payload or set(payload) - {'title', 'icon'}:
                            raise ValueError('work_project_payload_invalid')
                        accepted = {}
                        if 'title' in payload:
                            accepted['title'] = _title(payload['title']); _title_unique(conn, accepted['title'], stream_id, pid)
                        if 'icon' in payload:
                            accepted['icon'] = _icon(payload['icon'], accepted.get('title', project['title']))
                        project.update(accepted)
                    elif operation == 'set_lanes':
                        if set(payload) != {'lanes'}:
                            raise ValueError('work_project_payload_invalid')
                        accepted = {'lanes': _lanes(conn, payload['lanes'], stream_id, pid)}
                        project.update(accepted)
                    else:
                        if payload:
                            raise ValueError('work_project_payload_invalid')
                        accepted = {}; project['lanes'] = []; project['removed_at'] = stamp
                    conn.execute('UPDATE v2_work_projects SET title=?,icon=?,lanes_json=?,version=version+1,updated_at=?,removed_at=? WHERE project_id=?',
                                 (project['title'], project['icon'], _canonical(project['lanes']), stamp, project['removed_at'], pid))
                if fault:
                    fault('after_row')
                conn.execute('INSERT INTO v2_work_project_events VALUES (?,?,?,?,?,?,?,?,?,?)',
                             (request_id, pid, stream_id, operation, actor_stream_id, actor_generation,
                              expected_project_version, _canonical(accepted), digest, stamp))
                project = _row(conn.execute('SELECT * FROM v2_work_projects WHERE project_id=?', (pid,)).fetchone())
                event = _event(conn.execute('SELECT * FROM v2_work_project_events WHERE event_id=?', (request_id,)).fetchone())
                conn.commit()
                return {'duplicate': False, 'project': project, 'event': event}
            except BaseException:
                conn.rollback()
                raise
        return apply

    async def list(self, *, include_removed=False, limit=200, after_created_at=None, after_project_id=None):
        def read(conn):
            rows = counted_projects_conn(conn, include_removed)
            if after_created_at is not None:
                rows = [p for p in rows if (p['created_at'], p['project_id']) > (after_created_at, after_project_id)]
            page = rows[:limit]
            last = page[-1] if len(rows) > limit else None
            return {'type': 'work_projects.list.ok', 'projects': page,
                    'next_after_created_at': last['created_at'] if last else None,
                    'next_after_project_id': last['project_id'] if last else None}
        return await self.server.store.read_feature(read)

    async def show(self, project_id):
        def read(conn):
            project = next((p for p in counted_projects_conn(conn, True) if p['project_id'] == project_id), None)
            if project is None:
                raise ValueError('work_project_not_found')
            total = conn.execute('SELECT count(*) FROM v2_work_project_events WHERE project_id=?', (project_id,)).fetchone()[0]
            events = conn.execute('SELECT * FROM v2_work_project_events WHERE project_id=? ORDER BY created_at DESC,event_id DESC LIMIT 100', (project_id,)).fetchall()
            return {'type': 'work_projects.show.ok', 'project': project, 'events': [_event(e) for e in reversed(events)], 'events_total': total}
        return await self.server.store.read_feature(read)

    async def on_list(self, msg):
        from sessions import VerbError
        self.admit(msg)
        limit, removed = msg.get("limit", 200), msg.get("include_removed", False)
        after, project_id = msg.get("after_created_at"), msg.get("after_project_id")
        if (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200
                or not isinstance(removed, bool) or (after is None) != (project_id is None)
                or (after is not None and (not isinstance(after, str) or not isinstance(project_id, str)))):
            raise VerbError("work_projects_list_invalid", "invalid list parameters")
        return await self.list(include_removed=removed, limit=limit, after_created_at=after, after_project_id=project_id)

    async def on_show(self, msg):
        from sessions import VerbError
        self.admit(msg)
        try:
            return await self.show(msg.get("project_id"))
        except ValueError as exc:
            raise VerbError(str(exc), "project not found") from exc
