"""Source goal facts and pure, bounded lane-goal projections."""
from __future__ import annotations

import copy
from datetime import date
import hashlib
import json
import re

import yaml

from .specs_parser import _section, _without_fences
from .lane_icons import validate_icon

EPIC_ID = re.compile(r'^epic_[a-z0-9_]+$')
LANE_ID = re.compile(r'^(?:wl-|assistant-lane-)[A-Za-z0-9_-]+$')
MAX_COUNT = 2147483647


class _GoalLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent) or getattr(event, 'anchor', None) or getattr(event, 'tag', None):
            raise ValueError('work_goal_yaml_graph_or_tag')
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ValueError('work_goal_yaml_duplicate_key')
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def parse_goal_facts(text: str) -> dict:
    match = re.match(r'\A---[^\S\n]*\n(.*?)^---[^\S\n]*(?:\n|$)', text, re.M | re.S)
    if not match:
        raise ValueError('work_goal_frontmatter_invalid')
    metadata = yaml.load(match[1], Loader=_GoalLoader)
    if not isinstance(metadata, dict) or metadata.get('type') != 'epic':
        raise ValueError('work_goal_type_invalid')
    identity = metadata.get('id')
    if not isinstance(identity, str) or not EPIC_ID.fullmatch(identity):
        raise ValueError('work_goal_id_invalid')
    title, summary = metadata.get('title'), metadata.get('summary')
    if any(not isinstance(value, str) or not value.strip() for value in (title, summary)):
        raise ValueError('work_goal_text_invalid')
    title.encode('utf-8')
    lane = metadata.get('lane_id')
    section = _section(_without_fences(text), 'Goal') or ''
    # Legacy charters remain observations, without inventing a scoped goal.
    if lane is not None:
        if not isinstance(lane, str) or not LANE_ID.fullmatch(lane):
            raise ValueError('work_goal_lane_invalid')
        if not section.strip():
            raise ValueError('work_goal_done_condition_missing')
    rank = metadata.get('rank', 1000)
    if type(rank) is not int or not 0 <= rank <= MAX_COUNT:
        raise ValueError('work_goal_rank_invalid')
    from .checkpoint_policy import bounded_prose
    goal = bounded_prose(section)
    summary_prose = bounded_prose(summary)
    from .summary_prose import field_line
    result = {'epic_id': identity, 'title': title, 'lane_id': lane, 'rank': rank,
              '_detail': {'summary_text': summary_prose['text'], 'summary_text_truncated': summary_prose['truncated'],
                          'summary_line': field_line('goal_summary', summary),
                          'goal_text': goal['text'], 'goal_text_truncated': goal['truncated']}}
    done = re.search(r'(?:\A|\n[ \t]*\n)[ \t]*Done when\b', section)
    if done:
        result['_done_when'] = ' '.join(section[done.start():].split())[:280]
    if ('parked_at' in metadata) != ('parked_reason' in metadata):
        raise ValueError('park date and reason must appear together')
    for field in ('target_date', 'parked_at'):
        if field in metadata:
            value = metadata[field]
            if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
                raise ValueError('work_goal_date_invalid')
            date.fromisoformat(value)
            result[field] = value
    if 'parked_reason' in metadata:
        reason = metadata['parked_reason']
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 280 or reason.splitlines() != [reason]:
            raise ValueError('park reason must have 1 to 280 characters on one line')
        result['parked_reason'] = reason
    if 'icon' in metadata:
        result['icon'] = validate_icon(metadata['icon'])
    if 'status' in metadata:
        raise ValueError('work_goal_authored_status')
    return result


def derive_lane_id(composite_stream_id: str, adoption_key: str) -> str:
    """The one id a new adopted lane gets, shared by adopt, preview and the command."""
    return 'wl-' + hashlib.sha256((composite_stream_id + '\x00' + adoption_key).encode()).hexdigest()[:24]


def advance_goals(previous: dict, scan: dict, known_lanes: set[str]) -> dict:
    """Persist last-good charter facts in the existing work-index snapshot."""
    candidates = scan.get('goal_candidates', {})
    result = {}
    for identity in sorted(previous.keys() | candidates.keys()):
        prior = copy.deepcopy(previous.get(identity) or {})
        current = candidates.get(identity, [])
        quality, error, accepted = 'missing', 'work_goal_file_missing', None
        pending = None
        if not scan['available'] or not scan.get('goals_available', True):
            quality, error = 'stale', scan.get('goal_error') or scan.get('error') or 'work_goal_root_unavailable'
        elif len(current) > 1:
            quality, error = 'ambiguous', 'work_goal_id_ambiguous'
        elif current:
            item = current[0]
            quality, error = item['quality'], item.get('error')
            if quality == 'fresh':
                lane = item['facts']['lane_id']
                if lane is not None and lane not in known_lanes:
                    quality, error = 'error', 'work_goal_lane_unknown'
                    # The scan read a valid, unique charter that names a lane the
                    # daemon does not know yet. Keep its parsed facts so adopt can
                    # accept it the moment that lane is created or promoted. Only
                    # adopt reads this key; it is dropped on acceptance, lane
                    # change or disappearance. Invalid or duplicated charters
                    # never reach here, so they carry no pending facts.
                    pending = {'facts': item['facts'], 'source_hash': item['source_hash'],
                               'path': item['path']}
                else:
                    accepted = item
        elif prior.get('path') in scan.get('goal_errors', {}):
            item = scan['goal_errors'][prior['path']]
            quality, error = item['quality'], item.get('error')
        if accepted is not None:
            prior.update(facts=accepted['facts'], source_hash=accepted['source_hash'], path=accepted['path'])
        prior.update(quality=quality, error=error)
        if pending is not None:
            prior['pending'] = pending
        else:
            prior.pop('pending', None)
        result[identity] = prior
    return result


def goal_id(epic_id: str) -> str:
    return 'g_' + hashlib.sha256(epic_id.encode('utf-8')).hexdigest()[:24]


def wire_title(title: str) -> str:
    low, high = 0, len(title)
    while low < high:
        middle = (low + high + 1) // 2
        if len(json.dumps(title[:middle], ensure_ascii=False).encode('utf-8')) <= 120:
            low = middle
        else:
            high = middle - 1
    return title[:low]


MOVING = ('analysis', 'in_progress', 'needs_qa')
# Selection group per class: working and moving first, then blocked, then the rest.
# An all-waiting goal ('x', view fields only) is not actionable.
CLASS_GROUP = {'w': 0, 'm': 0, 'b': 1, 'q': 2, 'd': 2, 'x': 3}


def _status(member: dict):
    return member.get('_goal_status', member.get('status'))


def goal_progress(members: list[dict], *, certain: bool = True) -> dict:
    status = _status
    included = [member for member in members if status(member) != 'deprecated']
    total = len(included)
    done = sum(status(member) == 'completed' for member in included)
    if total > MAX_COUNT:
        raise ValueError('work_lane_goal_count_overflow')
    fresh = certain and all(member.get('observation', {}).get('quality') == 'fresh' for member in included)
    state = ('not_started' if not total else 'done' if fresh and done == total
             else 'not_started' if fresh and all(status(member) == 'backlog' for member in included)
             else 'in_progress')
    return {'state': state, 'done': done, 'total': total}


def lane_work_status(goals: dict, members: list[dict], index_available: bool) -> str:
    """'finished' | 'unfinished' | 'uncertain' for one lane under the open rule.

    A lane has unfinished work when at least one of its goals is not done or at
    least one open unplaced item remains; an empty goal counts as not done. The
    daemon acts only when it is certain: the work index is available, every goal
    record scoped to the lane is fresh and every member observation is fresh.
    """
    if not index_available:
        return 'uncertain'
    if any((record or {}).get('quality') != 'fresh' for record in goals.values()):
        return 'uncertain'
    if any((member.get('observation') or {}).get('quality') != 'fresh' for member in members):
        return 'uncertain'
    for identity in goals:
        wire = goal_id(identity)
        owned = [member for member in members if member.get('goal_id') == wire]
        if goal_progress(owned, certain=True)['state'] != 'done':
            return 'unfinished'
    if any(not member.get('goal_id') and _status(member) not in ('completed', 'deprecated')
           for member in members):
        return 'unfinished'
    return 'finished'


def _moving(member, attended_ids):
    """Started work is moving with or without a lead; analysis needs a seat when seats are known."""
    status = _status(member)
    return status in MOVING and (status != 'analysis' or attended_ids is None or member['spec_id'] in attended_ids)


def goal_class(members: list[dict], working_ids: set[str], attended_ids=None) -> str:
    """One of done/working/moving/blocked/queued as d/w/m/b/q, in that order."""
    counted = [member for member in members if _status(member) != 'deprecated']
    if counted and all(_status(member) == 'completed' for member in counted):
        return 'd'
    if any(_status(member) != 'completed' and member['spec_id'] in working_ids for member in counted):
        return 'w'
    if any(_moving(member, attended_ids) for member in counted):
        return 'm'
    return 'b' if any(_status(member) == 'blocked' for member in counted) else 'q'


def goal_view_class(members: list[dict], working_ids: set[str], attended_ids=None, waits=None) -> str:
    """goal_class for updated readers: a valid wait is never a blocker, and an all-waiting goal is 'x'."""
    waits = waits or {}
    letter = goal_class(members, working_ids, attended_ids)
    if letter not in 'bq':
        return letter
    unfinished = [member for member in members if _status(member) not in ('completed', 'deprecated')]
    if unfinished and all(member['spec_id'] in waits for member in unfinished):
        return 'x'
    return 'b' if any(_status(member) == 'blocked' and member['spec_id'] not in waits for member in unfinished) else 'q'


def goal_wait(members: list[dict], waits) -> dict | None:
    """Waiting members of a goal and their earliest review, counted over full membership."""
    due = [waits[member['spec_id']] for member in members
           if member['spec_id'] in waits and _status(member) != 'deprecated']
    return {'items': len(due), 'next_check': min(due, key=_instant)} if due else None


def _instant(stamp):
    from datetime import datetime
    return datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()


def goal_detail(members: list[dict], working: bool, attended_ids=None, waits=None) -> dict:
    """Detail-only goal facts over the goal's full membership."""
    counted = [member for member in members if _status(member) != 'deprecated']
    # The same open, non-exempt population aggregate_members uses for the lane.
    population = [member for member in members if member.get('status') not in
                  ('completed', 'deprecated', 'missing', 'ambiguous') and not member.get('estimate_exempt', False)]
    known = population and all(member.get('estimate') is not None
                               and member.get('observation', {}).get('quality') == 'fresh' for member in population)
    stamps = [member['_progress_at'] for member in members if member.get('_progress_at')]
    return {'moving': sum(_moving(member, attended_ids) for member in counted),
            'blocked': sum(_status(member) == 'blocked' for member in counted), 'working': working,
            **({'waiting': sum(member['spec_id'] in waits for member in counted)} if waits else {}),
            'left_h': min(round(sum(member['estimate']['median'] for member in population), 1), 99999.9) if known else None,
            'progress_at': max(stamps) if stamps else None}


def goal_eta(members, leads, now):
    from datetime import datetime, timezone
    stamps = [leads[m['spec_id']] for m in members
              if m.get('status') == 'in_progress' and m['spec_id'] in leads]
    if not stamps or not all(stamps):
        return None
    try:
        instants = [_instant(stamp) for stamp in stamps]
        if min(instants) < _instant(now):
            return None
        return datetime.fromtimestamp(max(instants), timezone.utc).isoformat().replace('+00:00', 'Z')
    except (ValueError, TypeError, OverflowError, AttributeError):
        return None


def project_goals(lane: dict, *, all_goals: bool = False) -> dict:
    goals, seen, classes, views, waits_by_goal = [], set(), {}, {}, {}
    parked_goals = set()
    members = lane.get('_members') or []
    working_ids = lane.get('_working_specs') or set()
    attended_ids = lane.get('_attended_specs')
    waits = lane.get('_waits') or {}
    for identity, record in sorted((lane.get('_goals') or {}).items()):
        facts = record['facts']
        wire_id = goal_id(identity)
        if wire_id in seen:
            raise ValueError('work_goal_id_collision')
        seen.add(wire_id)
        owned = [member for member in members if member.get('goal_id') == wire_id]
        classes[wire_id] = goal_class(owned, working_ids, attended_ids)
        views[wire_id] = goal_view_class(owned, working_ids, attended_ids, waits)
        waits_by_goal[wire_id] = goal_wait(owned, waits)
        if 'parked_at' in facts:
            parked_goals.add(wire_id)
        detail = (goal_detail(owned, classes[wire_id] == 'w', attended_ids, waits)
                  if all_goals or '_updates' in lane else {})
        if '_updates' in lane:
            if not all_goals:
                detail = {key: detail[key] for key in ('moving', 'blocked', 'left_h')}
            else:
                detail['done_when'] = facts.get('_done_when')
                detail['latest_update'] = lane['_goal_updates'][wire_id]
            detail.update(waiting=(waits_by_goal[wire_id] or {}).get('items', 0),
                          eta_at=goal_eta(owned, lane['_lead_etas'], lane['_now']))
        goals.append({'goal_id': wire_id, 'title': wire_title(facts['title']),
                      **goal_progress(owned, certain=record['quality'] == 'fresh' and lane.get('_work_index_available', False)),
                      'rank': facts['rank'],
                      **({'icon': facts['icon']} if 'icon' in facts else {}),
                      **({'target_date': facts['target_date']} if 'target_date' in facts else {}),
                      **({'parked_at': facts['parked_at']} if (all_goals or '_updates' in lane) and wire_id in parked_goals else {}),
                      **({'wait': waits_by_goal[wire_id]} if waits_by_goal[wire_id] else {}),
                      **detail})

    def order(goal):
        return (goal['goal_id'] in parked_goals, goal['rank'], goal['goal_id'])

    def preview_order(goal):
        parked, rank, identity = order(goal)
        letter = views[identity]
        if not waits:
            return (parked, CLASS_GROUP[letter], rank, identity)
        # With waits: actionable goals first, then waits by earliest review, then finished goals.
        review = _instant(waits_by_goal[identity]['next_check']) if letter == 'x' else 0
        return (parked, 4 if letter == 'd' else CLASS_GROUP[letter], review, rank, identity)

    def view_order(goal):
        # Active goals keep operator order; all-waiting goals follow by earliest review, then finished, then parked.
        parked, rank, identity = order(goal)
        letter = views[identity]
        group = 2 if letter == 'd' else 1 if letter == 'x' else 0
        review = _instant(waits_by_goal[identity]['next_check']) if letter == 'x' else 0
        return (parked, group, review, rank, identity)

    goals.sort(key=order)
    if len(goals) > MAX_COUNT:
        raise ValueError('work_lane_goal_count_overflow')
    if len(goals) <= 64:
        for pos, goal in enumerate(goals):
            goal['pos'] = pos
    if waits:
        # The parallel view order covers every goal; the legacy road keeps its 64-goal cap.
        for pos, goal in enumerate(sorted(goals, key=view_order)):
            goal['view_pos'] = pos
    selected = goals if all_goals else sorted(
        sorted(goals, key=preview_order)[:8], key=order)
    result = {'goals': selected, 'goals_total': len(goals)}
    if len(goals) <= 64:
        result['goal_road'] = ''.join(classes[goal['goal_id']] for goal in goals)
    if waits:
        result['goal_view_road'] = ''.join(views[goal['goal_id']] for goal in sorted(goals, key=view_order))
    legacy = [member for member in members if not member.get('goal_id') and _status(member) != 'deprecated']
    default = goal_class(legacy, working_ids, attended_ids) if legacy else None
    default_view = goal_view_class(legacy, working_ids, attended_ids, waits) if legacy else None
    if legacy:
        # Detail facts read every unplaced member; goal_detail leaves deprecated ones out of its counts.
        unplaced = [member for member in members if not member.get('goal_id')]
        default_wait = goal_wait(legacy, waits)
        result['default_goal'] = {**goal_progress(legacy, certain=lane.get('_work_index_available', False)),
                                  **({'wait': default_wait} if default_wait else {}),
                                  **(goal_detail(unplaced, default == 'w', attended_ids, waits) if all_goals else {})}
    letters = [classes[goal['goal_id']] for goal in goals] + ([default] if default else [])
    # Working goals count as moving.
    result['goal_classes'] = ''.join(classes[goal['goal_id']] for goal in selected) + (default or '-')
    result['goal_counts'] = [sum(letter in 'wm' for letter in letters), letters.count('b'),
                             letters.count('q'), letters.count('d')]
    if not waits:
        return _with_revision(result, lane)
    # Parallel fields, sent only while a wait is valid; older readers keep the raw blocked letters and four counts.
    seen_views = [views[goal['goal_id']] for goal in goals] + ([default_view] if default_view else [])
    result['goal_view_classes'] = ''.join(views[goal['goal_id']] for goal in selected) + (default_view or '-')
    result['goal_view_counts'] = [sum(letter in 'wm' for letter in seen_views), seen_views.count('b'),
                                  seen_views.count('q'), seen_views.count('d'), seen_views.count('x')]
    return _with_revision(result, lane)


def _with_revision(result: dict, lane: dict) -> dict:
    if lane.get('_detail_revision'):
        result['detail_revision'] = lane['_detail_revision']
    return result


def detail_revision(members: list[tuple], goals: list[tuple], state: dict) -> str:
    payload = {'format': 1, 'members': sorted(members), 'goals': sorted(goals),
               'available': bool(state['available']), 'error': state.get('error')}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':')).encode('utf-8')).hexdigest()
