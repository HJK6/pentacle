"""Maintain stored work projects through the assistant transport."""
import json
import sys
from .work_lane_cli import DEFAULT_COMPOSITE, _call, _finish
from .send_boundary import ServiceCredentialUnavailable


def run(args):
    try:
        if args.project_command == 'list':
            request = {'type': 'work_projects.list', 'include_removed': args.include_removed}
            projects = []
            while True:
                response = _call(args, request)
                if response.get('type') != 'work_projects.list.ok':
                    return _finish(response)
                projects.extend(response['projects'])
                cursor = response.get('next_after_project_id')
                if cursor is None:
                    break
                request.update(after_project_id=cursor, after_created_at=response['next_after_created_at'])
            response['projects'] = projects
            response['next_after_created_at'] = response['next_after_project_id'] = None
        elif args.project_command == 'show':
            response = _call(args, {'type': 'work_projects.show', 'project_id': args.project_id})
        else:
            operation = args.project_command.replace('-', '_')
            payload = {}
            if operation in ('create', 'set_text'):
                payload.update({k: getattr(args, k) for k in ('title', 'icon') if getattr(args, k, None) is not None})
            if operation in ('create', 'set_lanes'):
                payload['lanes'] = args.lane or []
            message = {'type': 'assistant.operation', 'request_id': args.request_id,
                       'composite_stream_id': args.composite_stream_id, 'dispatch_id': 'none',
                       'operation': 'work_project.' + operation, 'payload': payload}
            if operation != 'create':
                message.update(project_id=args.project_id, expected_project_version=args.expected_version)
            response = _call(args, message)
        if getattr(args, 'json', False) or args.project_command not in ('list', 'show') or not str(response.get('type', '')).endswith('.ok'):
            return _finish(response)
        if args.project_command == 'list':
            for project in response['projects']:
                hidden = not project.get('removed_at') and project.get('open_lanes', 2) < 2
                print(f"{project['project_id']}  v{project['version']}  {project['title']}  {project['icon']}  {', '.join(project['lanes'])}"
                      + ('  (hidden: fewer than two unfinished lanes)' if hidden else ''))
        else:
            print(json.dumps(response['project'], ensure_ascii=False))
            for event in response['events']:
                print(json.dumps(event, ensure_ascii=False))
        return 0
    except ServiceCredentialUnavailable:
        raise
    except Exception as exc:
        print(f'agent-orch work-project: {exc}', file=sys.stderr)
        return 1


def add_parser(subparsers):
    parser = subparsers.add_parser('work-project', help='read and maintain work projects')
    sub = parser.add_subparsers(dest='project_command', required=True)
    for name in ('list', 'show', 'create', 'set-text', 'set-lanes', 'remove'):
        p = sub.add_parser(name)
        p.add_argument('--composite-stream-id', default=DEFAULT_COMPOSITE or None, required=not DEFAULT_COMPOSITE)
        p.add_argument('--timeout', type=float, default=30.0)
        if name in ('list', 'show'):
            p.add_argument('--json', action='store_true')
        if name == 'list':
            p.add_argument('--include-removed', action='store_true')
        if name in ('show', 'set-text', 'set-lanes', 'remove'):
            p.add_argument('project_id')
        if name in ('create', 'set-text', 'set-lanes', 'remove'):
            p.add_argument('--request-id', required=True)
        if name in ('set-text', 'set-lanes', 'remove'):
            p.add_argument('--expected-version', required=True, type=int)
        if name in ('create', 'set-text'):
            p.add_argument('--title', required=name == 'create')
            p.add_argument('--icon', required=name == 'create', help='symbol key; list them with `agent-orch work-lane icons`')
        if name in ('create', 'set-lanes'):
            p.add_argument('--lane', action='append')
        p.set_defaults(func=run)
