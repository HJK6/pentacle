#!/usr/bin/env python3
"""A fake Cursor command line for tests and dev-daemon proofs. Stdlib only.

It never contacts Cursor. Point a dev daemon at it with
``--cursor-agent-bin <this file> --cursor-version 2026.10.22-27dcf5f``.

State and call log live in one directory: ``$CURSOR_STUB_DIR`` when set, else
``<invoked path>.d`` beside the invoked file (copy the stub to its own folder;
admission resolves symlinks). ``state.json`` there is read on every call, so a
proof can flip sign-in without a restart. Keys, all optional:

  version       ``--version`` output (default 2026.10.22-27dcf5f)
  signed_in     ``status`` isAuthenticated (default true)
  status        ok | bad | missing | exit (default ok)
  about         free | paid | missing | bad (default free)
  paid_plan     subscriptionTier for ``about: paid`` (default Pro)
  create        ok | bad (default ok)
  slow          version | status | about | create-chat: that step sleeps
  slow_seconds  how long the slow step sleeps (default 30)
  fixtures      folder holding cursor_auto.ndjson and cursor_tool.ndjson
                (default: this file's folder)

Every call appends one JSON line to ``calls.jsonl``: kind, argv, the parsed
options and prompt for a turn, pid and pgid.

A print-mode turn replays a recorded stream with the requested chat id and the
prompt substituted. A marker anywhere in the prompt picks the turn:

  [stub:tool]         the recorded read-tool turn
  [stub:slow]         starts a grandchild, then sleeps 60 s (interrupt target)
  [stub:plan]         ActionRequiredError on stderr split over two writes, exit 1
  [stub:plan-result]  the same refusal plus an error result record, exit 1
  [stub:error]        an error result record of another class, exit 1
  [stub:no-result]    repeats the prompt, then exits 0 without a result
  [stub:silent]       exits 0 without any record
  [stub:mismatch]     init names a different chat (identity mismatch)

Any other prompt replays the recorded one-word reply as ``OK <last word>``.
"""
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

DEFAULT_VERSION = '2026.10.22-27dcf5f'
TURN_OPTIONS = ('--workspace', '--resume', '--output-format', '--model')
TURN_FLAGS = ('-p', '--trust', '--force', '--disable-auto-update', '--stream-partial-output')


def stub_dir():
    configured = os.environ.get('CURSOR_STUB_DIR')
    path = Path(configured) if configured else Path(sys.argv[0] + '.d')
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_state(folder):
    try:
        state = json.loads((folder / 'state.json').read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def log_call(folder, kind, **fields):
    entry = {'kind': kind, 'argv': sys.argv[1:], 'pid': os.getpid(), 'pgid': os.getpgrp(), **fields}
    with (folder / 'calls.jsonl').open('a') as log:
        log.write(json.dumps(entry) + '\n')


def maybe_slow(state, step):
    if state.get('slow') == step:
        time.sleep(float(state.get('slow_seconds', 30)))


def parse_turn(args):
    """Model the pinned release's option boundary, including last-option-wins."""
    options, operands, i = {}, [], 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == '--':
            operands.extend(args[i:])
            break
        name, sep, value = arg.partition('=')
        if name in TURN_OPTIONS:
            if not sep:
                value = args[i]
                i += 1
            options[name] = value
        elif arg in TURN_FLAGS:
            pass
        elif arg.startswith('-') and len(arg) > 1:
            return None, None
        else:
            operands.append(arg)
    return options, ' '.join(operands)


def recorded(state, name, chat, prompt):
    folder = Path(state.get('fixtures') or Path(__file__).resolve().parent)
    records = [json.loads(line) for line in (folder / name).read_text().splitlines() if line.strip()]
    for record in records:
        if 'session_id' in record:
            record['session_id'] = chat
        if record.get('type') == 'user':
            record['message']['content'] = [{'type': 'text', 'text': prompt}]
    return records


def emit(record):
    print(json.dumps(record), flush=True)


def turn(folder, state, args):
    options, prompt = parse_turn(args)
    if options is None:
        log_call(folder, 'turn_rejected')
        print('unknown option', file=sys.stderr)
        return 1
    log_call(folder, 'turn', options=options, prompt=prompt)
    chat = options.get('--resume', '')
    init_chat = 'ffffffff-0000-4000-8000-000000000000' if '[stub:mismatch]' in prompt else chat
    if '[stub:tool]' in prompt:
        for record in recorded(state, 'cursor_tool.ndjson', init_chat, prompt):
            emit(record)
        return 0
    if '[stub:silent]' in prompt:
        return 0
    stream = recorded(state, 'cursor_auto.ndjson', init_chat, prompt)
    head = [r for r in stream if r.get('type') in ('system', 'user')]
    for record in head:
        emit(record)
    if '[stub:plan' in prompt:
        if '[stub:plan-result]' in prompt:
            emit({'type': 'result', 'subtype': 'error', 'is_error': True, 'session_id': chat,
                  'result': 'stub provider detail'})
        # The class name arrives split across two reads.
        sys.stderr.write('Action')
        sys.stderr.flush()
        time.sleep(.2)
        sys.stderr.write('RequiredError: stub provider detail\n')
        sys.stderr.flush()
        return 1
    if '[stub:error]' in prompt:
        emit({'type': 'result', 'subtype': 'error', 'is_error': True, 'session_id': chat,
              'result': 'stub provider detail'})
        return 1
    if '[stub:no-result]' in prompt:
        return 0
    if '[stub:slow]' in prompt:
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
        log_call(folder, 'turn_child', child_pid=child.pid)

        def stop(*_):
            child.terminate()
            child.wait()
            sys.exit(143)
        signal.signal(signal.SIGTERM, stop)
        time.sleep(60)
        child.terminate()
        child.wait()
    words = re.findall(r'[A-Za-z0-9]+', re.sub(r'\[stub:[a-z-]+\]', ' ', prompt))
    reply = 'OK ' + words[-1] if words else 'OK'
    for record in stream[len(head):]:
        if record.get('type') == 'assistant':
            record['message']['content'] = [{'type': 'text', 'text': reply}]
        if record.get('type') == 'result':
            record['result'] = reply
        emit(record)
    return 0


def main():
    folder = stub_dir()
    state = load_state(folder)
    args = sys.argv[1:]
    command = args[0] if args else ''
    if command == '--version':
        log_call(folder, 'version')
        maybe_slow(state, 'version')
        print(state.get('version', DEFAULT_VERSION))
        return 0
    if command == 'status':
        log_call(folder, 'status')
        maybe_slow(state, 'status')
        mode = state.get('status', 'ok')
        if mode == 'exit':
            return 1
        print({'bad': 'not json', 'missing': '{}'}.get(mode) or json.dumps(
            {'isAuthenticated': state.get('signed_in', True) is not False}))
        return 0
    if command == 'about':
        log_call(folder, 'about')
        maybe_slow(state, 'about')
        mode = state.get('about', 'free')
        about = {'cliVersion': state.get('version', DEFAULT_VERSION)}
        if mode == 'free':
            about['subscriptionTier'] = 'Free'
        elif mode == 'paid':
            about['subscriptionTier'] = state.get('paid_plan', 'Pro')
        elif mode == 'bad':
            print('not json')
            return 0
        print(json.dumps(about))
        return 0
    if command == 'create-chat':
        log_call(folder, 'create-chat')
        maybe_slow(state, 'create-chat')
        print('bad' if state.get('create') == 'bad' else str(uuid.uuid4()), flush=True)
        if os.isatty(1):  # like the real release, which shows the text cursor again when it ends
            print('\x1b[?25h', end='', flush=True)
        # The real command needs a terminal.
        return 0 if os.isatty(0) and os.isatty(1) else 9
    return turn(folder, state, args)


if __name__ == '__main__':
    raise SystemExit(main())
