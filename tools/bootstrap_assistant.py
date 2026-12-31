#!/usr/bin/env python3
"""Provision a protected backend; emit private config for an owner-run restart.

No service management, default endpoint, direct database writes or agent-token
role grant. Authentication is the daemon's existing operator challenge/proof.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
from urllib.parse import urlsplit
import uuid

ROOT = Path(__file__).resolve().parents[1]


# What an assistant runs when the person names nothing else. An update never changes an assistant that is set up.
DEFAULTS = {'claude': ('claude-opus-5-6', 'high'), 'codex': ('gpt-6.3-astra', 'medium')}


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--url', required=True)
    p.add_argument('--credential-file', type=Path, required=True)
    p.add_argument('--physical-host', required=True)
    p.add_argument('--name', required=True)
    p.add_argument('--provider', choices=('claude', 'codex', 'gemini'), required=True)
    p.add_argument('--account', help='explicit account alias; omission uses the target default')
    p.add_argument('--model', help='default: ' + ', '.join(f'{model} for {name}' for name, (model, _) in DEFAULTS.items()))
    p.add_argument('--effort', help='default: ' + ', '.join(f'{effort} for {name}' for name, (_, effort) in DEFAULTS.items()))
    p.add_argument('--private-workspace', type=Path, required=True)
    p.add_argument('--instructions-file', type=Path, required=True)
    p.add_argument('--timeout', type=float, default=90)
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--readback', action='store_true', help='verify an owner-restarted daemon against the existing receipt')
    return p


class SetupError(RuntimeError):
    """Plain words for the person who runs this. Nothing in it comes from the server."""


class TryFailed(SetupError):
    """This try is over. What it started is ended before the person reads why."""


def private_new(path: Path, data: str, *, replace=False):
    """Publish a complete owner-only file. Only an own unfinished setup may replace what it wrote before."""
    temporary = path.parent / ('.bootstrap-' + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        if replace and not path.is_symlink():
            os.replace(temporary, path)
        else:
            os.link(temporary, path)  # fails closed on an existing file or symlink
    finally:
        temporary.unlink(missing_ok=True)


def choose(args):
    """Fill in what was not named and say what the assistant will run."""
    model, effort = DEFAULTS.get(args.provider, (None, None))
    if args.model is None or args.effort is None:
        receipt = args.private_workspace.expanduser() / 'assistant-receipt.json'
        if args.readback and receipt.is_file():
            saved = json.loads(receipt.read_text(encoding='utf-8'))['requested_tuple']
            model, effort = saved['model'], saved['effort']
        elif model is None:
            raise SetupError(f'Name the model and the effort for {args.provider} with --model and --effort. '
                             'The command agent-orch models lists the names.')
        args.model, args.effort = args.model or model, args.effort or effort
    if not args.readback:
        print(f'{args.name} will run {args.provider}/{args.model}/{args.effort}. To choose another model, add --model and '
              '--effort. The command agent-orch models lists the names.', file=sys.stderr)


def prepare(args):
    endpoint = urlsplit(args.url)
    if (endpoint.scheme not in ('ws', 'wss') or not endpoint.hostname
            or endpoint.username or endpoint.password or endpoint.fragment or endpoint.query):
        raise ValueError('an explicit ws/wss endpoint without embedded credentials is required')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', args.physical_host):
        raise ValueError('physical host must be one machine identifier')
    if not args.name.strip() or len(args.name) > 120 or any(ord(c) < 32 for c in args.name):
        raise ValueError('name must be 1–120 printable characters')
    if args.name != args.name.strip():
        raise ValueError('name must not have surrounding whitespace')
    if args.timeout <= 0 or not args.model.strip() or not args.effort.strip():
        raise ValueError('positive timeout and explicit model/effort are required')
    if args.account is not None and (args.provider not in ('codex', 'claude')
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', args.account)):
        raise ValueError('invalid or unsupported explicit account')
    workspace = args.private_workspace.expanduser().absolute()
    if workspace.resolve().is_relative_to(ROOT):
        raise ValueError('private workspace must be outside the public checkout')
    if workspace.exists() and (not workspace.is_dir() or workspace.is_symlink()):
        raise ValueError('private workspace must be a directory, not a symlink')
    credential = args.credential_file.expanduser().resolve(strict=True)
    if not credential.is_file() or credential.stat().st_mode & 0o077:
        raise ValueError('operator credential must be an owner-only file')
    instructions = args.instructions_file.expanduser().resolve(strict=True)
    if credential.is_relative_to(ROOT) or instructions.is_relative_to(ROOT):
        raise ValueError('credentials and private instructions must be outside the public checkout')
    text = instructions.read_text(encoding='utf-8')
    if not text.strip():
        raise ValueError('instructions must be nonempty')
    paths = [workspace / name for name in ('assistant.env', 'assistant-config.json',
                                           'assistant-receipt.json', 'assistant-client.cjs',
                                           'assistant-bootstrap-intent.json')]
    if not args.readback and not args.dry_run:
        if paths[2].exists() or paths[2].is_symlink():
            raise SetupError(f'An assistant is already set up in {workspace}. Nothing was changed. '
                             'To check it, run the same command with --readback.')
        if not paths[4].is_file() and any(path.exists() or path.is_symlink() for path in paths):
            raise SetupError(f'{workspace} already holds assistant files that this setup did not write. Nothing was changed. '
                             'Choose another folder with --private-workspace.')
    return workspace, credential, instructions, text, paths


def selected_account_matches(session, args):
    actual = session.get('account_binding') or {}
    return args.account is None or (actual.get('alias') == args.account
        and actual.get('host') == args.physical_host and actual.get('provider') == args.provider
        and bool(actual.get('generation')))


def unfinished(path, plan):
    """The saved request of an earlier try, and whether the person chose something else since. None without one."""
    if not path.is_file():
        return None
    try:
        saved = json.loads(path.read_text(encoding='utf-8'))
        request = {key: saved[key] for key in ('request_id', 'idempotency_key', 'proposed_backend_stream_id')}
    except (ValueError, KeyError, TypeError):
        raise SetupError(f'The note of an earlier try, {path}, is damaged. Nothing was changed. '
                         'Remove that file if no assistant is running, then run this again.') from None
    choices = ('url', 'physical_host', 'name', 'requested_tuple', 'account', 'instructions_sha256')
    changed = any(saved.get(key) != plan.get(key) for key in choices)
    return {**request, 'changed': changed}


def wait_ready(operator, args, stream_id):
    deadline = time.monotonic() + args.timeout
    while True:
        session = operator.rpc({'type': 'inspect_stream', 'stream_id': stream_id}).get('session') or {}
        if session.get('bootstrap_state') == 'ready' or session.get('status') == 'closed':
            return session
        if time.monotonic() >= deadline:
            raise TimeoutError
        time.sleep(.1)


def end_try(connect, note):
    """End what this very try started and forget it. A start that hangs on a question never recovers by itself."""
    # A hanging start holds the agent until its own connection is closed, so this comes after it.
    try:
        stream_id = json.loads(note.read_text(encoding='utf-8'))['proposed_backend_stream_id']
        with connect() as operator:
            def is_open():
                found = operator.rpc({'type': 'inspect_stream', 'stream_id': stream_id})
                return (found.get('session') or {}).get('status') == 'open'
            if is_open():
                print('Ending this try. This can take two minutes.', file=sys.stderr)
                host, name = stream_id.split(':', 1)
                seat = {'host': host, 'session_name': name}
                # The service protects every assistant from being closed. This one never became one.
                operator.rpc({'type': 'role.set', 'request_id': str(uuid.uuid4()), **seat, 'role': 'worker'})
                operator.rpc({'type': 'close', 'request_id': str(uuid.uuid4()), **seat,
                              'reason': 'assistant setup did not finish', 'operator_confirm': True, 'force': True})
            if not is_open():
                note.unlink(missing_ok=True)
    except Exception:  # The note stays, and the next run goes on with the same request.
        pass


def likely(args):
    return (f'Check that {args.provider} starts and is signed in: run {args.provider} in a terminal on this computer '
            'and answer what it asks. Then run the same command again.')


def bootstrap(args):
    choose(args)
    workspace, credential, instructions, text, paths = prepare(args)
    plan = {'schema_version': 1, 'url': args.url, 'physical_host': args.physical_host,
            'name': args.name, 'requested_tuple': {'provider': args.provider,
                'model': args.model, 'effort': args.effort},
            'composite_stream_id': args.physical_host + ':assistant',
            'private_workspace': str(workspace), 'output_paths': [str(p) for p in paths],
            'instructions_sha256': hashlib.sha256(text.encode()).hexdigest(),
            'recovery': 'off', 'requires_owner_restart': True}
    if args.account is not None:
        plan['account'] = args.account
    if args.dry_run:
        return {**plan, 'dry_run': True, 'mutated': False}
    # Imports happen only after dry-run; no connection or local state on a plan.
    sys.path[:0] = [str(ROOT / 'services/chat-stream-v2'), str(ROOT / 'services')]
    from tools.live_window import authenticated_operator_connection
    if args.readback:
        receipt = json.loads(paths[2].read_text(encoding='utf-8'))
        if (any(receipt.get(key) != plan[key] for key in ('url', 'physical_host', 'name', 'requested_tuple', 'instructions_sha256'))
                or receipt.get('account') != plan.get('account')):
            raise ValueError('readback inputs differ from the preserved bootstrap receipt')
        with authenticated_operator_connection(args.url, credential, args.timeout) as operator:
            binding = operator.rpc({'type': 'assistant.binding'})
            # Only a handover that the service itself proved writes this record. The receipt names the first assistant.
            moved = binding.get('source') == 'durable'
            bound = binding.get('stream_id') if moved else receipt['backend_stream_id']
            inspection = operator.rpc({'type': 'inspect_stream', 'stream_id': bound})
            composite = operator.rpc({'type': 'inspect_stream', 'stream_id': receipt['composite_stream_id']})
            lifecycle = operator.rpc({'type': 'assistant.lifecycle', 'action': 'inspect',
                                      'target_stream_id': bound})
        session = inspection.get('session') or {}
        effective = {'provider': session.get('provider'), 'model': session.get('effective_model'),
                     'effort': session.get('effective_effort')}
        if (binding.get('type') != 'assistant.binding.ok'
                or session.get('session_generation') != binding.get('generation')
                or session.get('bootstrap_state') != 'ready' or session.get('role') != 'assistant'
                or not moved and (binding.get('stream_id') != receipt['backend_stream_id']
                    or binding.get('generation') != receipt['backend_generation']
                    or effective != receipt['effective_tuple']
                    or not selected_account_matches(session, args)
                    or (args.account is not None and session.get('account_binding') != receipt.get('account_binding')))
                or session.get('parent_stream_id') or (lifecycle.get('target') or {}).get('eligible') is not True
                or (composite.get('session') or {}).get('title') != args.name):
            raise RuntimeError('restart readback failed exact binding/readiness/title verification')
        if moved:
            receipt = {**receipt, 'backend_stream_id': binding['stream_id'], 'backend_generation': binding['generation'],
                       'effective_tuple': effective, 'model_changed_since_setup': effective != receipt['effective_tuple']}
        return {**receipt, 'activation': 'restart_binding_verified', 'binding': binding}
    earlier = unfinished(paths[4], plan)
    workspace.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        started = start(args, plan, workspace, credential, text, paths[4], earlier)
    except TryFailed:
        # The service gives a hanging start up after three minutes at the latest and lets go of the agent then.
        end_try(lambda: connection(args, credential), paths[4])
        raise
    receipt = publish(args, plan, credential, instructions, paths, *started)
    # Comes last, so a try that fails or is corrected never chooses a model for new threads.
    return {**receipt, 'new_threads': remember_model(args, credential, receipt['effective_tuple'])}


def remember_model(args, credential, effective):
    """New threads use the model of the new assistant, unless a choice is already saved. Returns the saved choice."""
    choice = '/'.join(effective[key] for key in ('provider', 'model', 'effort'))
    try:
        with connection(args, credential) as operator:
            reply = operator.rpc({'type': 'thread_ledger.setting.set', 'name': 'thread.new_idea.planner',
                                  'value': choice, 'only_if_unset': True, 'host': args.physical_host})
        if reply.get('type') == 'thread_ledger.setting.set.ok':
            return reply.get('value')
    except Exception:  # The assistant is ready either way.
        pass
    print('The assistant is ready, but its model could not be saved for new threads. To save it, run: '
          f'agent-orch thread-ledger setting set thread.new_idea.planner {shlex.quote(choice)}', file=sys.stderr)
    return None


def connection(args, credential):
    from tools.live_window import authenticated_operator_connection
    return authenticated_operator_connection(args.url, credential, max(30, 200 - args.timeout))


def start(args, plan, workspace, credential, text, note, earlier):
    from tools.live_window import authenticated_operator_connection
    with authenticated_operator_connection(args.url, credential, args.timeout) as operator:
        # An enabled/pinned composite is an ambiguous existing installation.
        binding = operator.rpc({'type': 'assistant.binding'})
        if binding.get('type') != 'assistant.binding.ok':
            raise RuntimeError('initial daemon does not expose authenticated binding inspection')
        if ((operator.snapshot or {}).get('capabilities', {}).get('assistant_composite_v1')
                or binding.get('enabled') or binding.get('stream_id')):
            raise SetupError('This service already has an assistant. Nothing was changed.')
        running = [s.get('stream_id') or f"{s.get('host')}:{s.get('session_name')}"
                   for s in (operator.snapshot or {}).get('sessions', [])
                   # The list holds open agents only. Its rows carry no status.
                   if s.get('role') == 'assistant' and s.get('status') != 'closed' and s.get('host') == args.physical_host]
        own = earlier and earlier['proposed_backend_stream_id']
        if any(stream != own for stream in running):
            raise SetupError('Another assistant is already running on this computer: '
                             + ', '.join(s for s in running if s != own) + '. Nothing was changed.')
        if earlier and earlier['changed']:
            # That try has no receipt, so it never became the assistant. A person who corrects the command wants a new one.
            if own in running:
                end_try(lambda: connection(args, credential), note)
                if note.exists():
                    raise SetupError('An earlier try with other choices is still running and could not be ended. '
                                     'Wait three minutes, then run the same command again.')
            earlier = None
        if earlier is None:
            earlier = {'request_id': str(uuid.uuid4()), 'idempotency_key': str(uuid.uuid4()),
                       'proposed_backend_stream_id': args.physical_host + ':assistant-backend-' + uuid.uuid4().hex[:12]}
            # Durable before RPC. After a lost connection the same request is sent again,
            # and the daemon answers it with the assistant that it already started.
            private_new(note, json.dumps({**plan, **earlier,
                'next_action': 'Run the same command again. It goes on with this request.'}, indent=2) + '\n', replace=True)
        stream_id = earlier['proposed_backend_stream_id']
        try:
            spawned = operator.rpc({'type': 'spawn', 'host': args.physical_host,
                'session_name': stream_id.split(':', 1)[1], 'provider': args.provider, 'model': args.model,
                'effort': args.effort, 'role': 'assistant', 'visibility': 'visible',
                'parent_stream_id': None, 'cwd': str(workspace), 'title': args.name,
                'initial_prompt': text, 'request_id': earlier['request_id'], 'idempotency_key': earlier['idempotency_key'],
                **({'account': args.account} if args.account is not None else {})})
            session = wait_ready(operator, args, stream_id) if spawned.get('type') == 'spawn.ok' else {}
        except TimeoutError:
            raise TryFailed(f'The assistant was not ready after {args.timeout:g} seconds, so this try was ended. The likely '
                             f'cause is that {args.provider} waits for an answer or is not signed in. {likely(args)} '
                             'On a slow computer add --timeout 170.') from None
        if spawned.get('type') != 'spawn.ok':
            code = str(spawned.get('error_code') or 'spawn_failed')
            from boot_ready import NEEDS_PERSON, start_help
            if code in NEEDS_PERSON:
                raise TryFailed(start_help(code, args.physical_host, str(workspace)))
            names = 'The command agent-orch models lists the names. Then run the command again with one of them.'
            if code in ('spawn_model_unsupported', 'spawn_model_retired'):
                raise TryFailed(f'Pentacle does not know the model {args.model} for {args.provider}. {names}')
            if code in ('spawn_effort_unsupported', 'spawn_pair_unsupported'):
                raise TryFailed(f'The effort {args.effort} does not exist for {args.model}. {names}')
            raise TryFailed(f'The assistant could not start ({code}). {likely(args)}')
        if spawned.get('stream_id') != stream_id:
            raise RuntimeError('spawn returned an unexpected stream identity')
        if session.get('status') == 'closed':
            raise TryFailed(f'The assistant started and closed again. {likely(args)}')
        generation = session.get('session_generation')
        effective = {'provider': session.get('provider'), 'model': session.get('effective_model'),
                     'effort': session.get('effective_effort')}
        # The service writes a short model name out, so its own request is the measure.
        asked = {'provider': args.provider, 'model': session.get('requested_model') or args.model,
                 'effort': session.get('requested_effort') or args.effort}
        if effective != asked:
            raise TryFailed(f"{args.provider} runs {effective['model']} with {effective['effort']} effort instead of "
                            f"{asked['model']} with {asked['effort']} effort, so this try was ended. "
                            f"To use what it runs, add --model {effective['model']} --effort {effective['effort']}.")
        account = session.get('account_binding') or {}
        if not selected_account_matches(session, args):
            raise RuntimeError('backend account binding mismatch; inspect the retained bootstrap intent')
        lifecycle = operator.rpc({'type': 'assistant.lifecycle', 'action': 'inspect',
                                  'target_stream_id': stream_id})
        protected = lifecycle.get('target') or {}
        if (not generation or session.get('role') != 'assistant'
                or session.get('parent_stream_id') or session.get('status') != 'open'
                or protected.get('eligible') is not True
                or protected.get('session_generation') != generation):
            raise RuntimeError('backend readback does not match the requested protected top-level tuple')
    return stream_id, generation, effective, account


def publish(args, plan, credential, instructions, paths, stream_id, generation, effective, account):
    environment = {'PENTACLE_ASSISTANT_ROLE': 'assistant',
        'PENTACLE_ASSISTANT_COMPOSITE_ENABLED': '1',
        'PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID': plan['composite_stream_id'],
        'PENTACLE_ASSISTANT_COMPOSITE_TITLE': args.name,
        'PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID': stream_id,
        'PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION': generation}
    client = {'features': {'assistantRole': 'assistant', 'mic': False, 'chatUi': True},
              'chatStream': {'url': args.url, 'localHost': args.physical_host,
                             'hosts': [args.physical_host], 'tokenPath': str(credential)}}
    receipt = {**plan, 'dry_run': False, 'mutated': True, 'backend_stream_id': stream_id,
        'backend_generation': generation, 'bootstrap_state': 'ready',
        'protected_role_verified': True,
        'effective_tuple': effective, 'daemon_environment': environment,
        **({'account_binding': account} if args.account is not None else {}),
        'instructions_file': str(instructions), 'activation': 'owner_restart_required'}
    private_new(paths[0], ''.join(f'export {key}={shlex.quote(value)}\n' for key, value in environment.items()), replace=True)
    private_new(paths[1], json.dumps({'daemon_environment': environment, 'client': client}, indent=2) + '\n', replace=True)
    private_new(paths[3], 'module.exports = ' + json.dumps(client, indent=2) + ';\n', replace=True)
    # Comes last. With a receipt the setup counts as done and is never repeated.
    private_new(paths[2], json.dumps(receipt, indent=2) + '\n', replace=True)
    return receipt


def main():
    try:
        print(json.dumps(bootstrap(parser().parse_args()), sort_keys=True))
        return 0
    except Exception as error:
        # Do not echo server payloads, instruction text or credentials.
        print(json.dumps({'status': 'error', 'message': str(error)}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
