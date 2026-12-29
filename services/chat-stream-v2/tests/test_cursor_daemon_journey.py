"""Cursor seats through a real dev daemon, real tmux and the shared stub. No live Cursor.

Reuses the isolated restart-matrix daemon (`tests/soak/restart_matrix.py`), as
`test_close_restart_journey.py` does: `main.py` in its own process on a private
tmux socket, pointed at a copy of `tests/fixtures/cursor_stub_agent.py` with
`--cursor-agent-bin` and `--cursor-version`.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import launch
from _shared import operator_auth
from tests.soak import restart_matrix as rm
from tests.test_close_unanswered import _cli, _operator_send

pytestmark = pytest.mark.timeout(600)

FIXTURES = Path(__file__).parent / 'fixtures'
VERSION = '2026.10.22-27dcf5f'
PLAN = 'Cursor plan: Free. Cursor does not report how much allowance is left.'
REFUSED = 'Cursor refused this turn. The plan does not cover it or its allowance is used up.'
AUTO = {'input': 11224, 'output': 27, 'cache_read': 3968, 'cache_write': 0}
TOOL = {'input': 12228, 'output': 326, 'cache_read': 19072, 'cache_write': 0}


class Stub:
    def __init__(self, root: Path):
        self.agent = root / 'stub' / 'cursor-agent'
        self.agent.parent.mkdir(parents=True)
        self.agent.write_text('#!' + sys.executable + '\n' + (FIXTURES / 'cursor_stub_agent.py').read_text().split('\n', 1)[1])
        self.agent.chmod(0o700)
        self.folder = Path(str(self.agent) + '.d')
        self.folder.mkdir()
        self.state()

    def state(self, **state):
        (self.folder / 'state.json').write_text(json.dumps({'fixtures': str(FIXTURES), **state}))

    def calls(self, kind=None):
        path = self.folder / 'calls.jsonl'
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if kind is None or row['kind'] == kind]

    def prompts(self):
        return [call['prompt'] for call in self.calls('turn')]


@pytest.fixture
def cell(tmp_path):
    # CURSOR_JOURNEY_EVIDENCE keeps the daemon log and captures outside pytest's tmp.
    evidence = Path(os.environ.get('CURSOR_JOURNEY_EVIDENCE') or tmp_path / 'evidence') / uuid.uuid4().hex[:8]
    with rm.cell_env(tmp_path / 'cell', evidence) as cell:
        cell.stub = Stub(cell.root)
        cell.daemon.extra_args = ['--cursor-agent-bin', str(cell.stub.agent), '--cursor-version', VERSION]
        cell.daemon.bind_timeout_s = 60.0  # a loaded test host can take longer than 15 s to import
        path = cell.daemon.home / operator_auth.OperatorCredentialRegistry().path.relative_to(Path.home())
        registry = operator_auth.OperatorCredentialRegistry(path)
        registry.initialize()
        cell.credential = operator_auth.decode_envelope(registry.issue('pentacle')[1])
        cell.daemon.start()
        yield cell


def spawn(cell, name, **fields):
    payload = {'type': 'spawn', 'objective': 'Cursor journey seat', 'objective_supported': True,
               'provider': 'cursor', 'model': 'auto', 'effort': 'default', 'host': rm.LOCAL_HOST,
               'session_name': name, 'role': 'worker', 'visibility': 'default',
               'idempotency_key': f'cursor-{name}-{uuid.uuid4().hex[:6]}', **fields}
    return rm.rpc(cell.daemon.url, payload, timeout=90)


def row(cell, name):
    rows = cell.sql('SELECT s.*, g.generation AS session_generation FROM sessions AS s '
                    'JOIN v2_session_generations AS g ON g.host=s.host AND g.session_name=s.session_name '
                    'WHERE s.host=? AND s.session_name=?', (rm.LOCAL_HOST, name))
    assert len(rows) == 1, rows
    found = rows[0]
    found['observer_binding'] = json.loads(found['observer_binding'] or '{}')
    return found


def events(cell, name):
    rows = cell.sql('SELECT event_id, event_json FROM session_event_tail WHERE stream_id=? ORDER BY event_id',
                    (f'{rm.LOCAL_HOST}:{name}',))
    return [(r['event_id'], json.loads(r['event_json'])) for r in rows]


def texts(cell, name, kind=None):
    return [e['text'] for _, e in events(cell, name) if kind is None or e.get('kind') == kind]


def send(cell, name, text, **fields):
    reply = rm.rpc(cell.daemon.url, {'type': 'send', 'host': rm.LOCAL_HOST, 'session_name': name, 'text': text, **fields},
                   timeout=60)
    assert reply.get('type', '').endswith('.ok') or reply.get('ok') or reply.get('delivery') == 'landed', reply
    return reply


def wait(predicate, timeout=30, what='condition'):
    value = rm.wait_for(predicate, timeout=timeout, interval=.1)
    assert value, what
    return value


def inspect(cell, name):
    env = rm.cli_env(cell, None)
    result = subprocess.run([sys.executable, '-m', 'agent_orch.cli', 'inspect', f'{rm.LOCAL_HOST}:{name}', '--json'],
                            env=env, cwd=cell.root, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)['session']


def shown(cell, name):
    """What the chat shows a client that opens it now."""
    rc, out, err = orch(cell, 'inspect', f'{rm.LOCAL_HOST}:{name}', '--event-tail', '40', '--json')
    assert rc == 0, (out, err)
    return [event['text'] for event in json.loads(out)['recent_events']]


def inspect_usage(cell, name):
    return inspect(cell, name)['usage']


def plus(*vectors):
    return {k: sum(v[k] for v in vectors) for k in AUTO}


def pgid_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def test_turns_stop_refusals_usage_and_restart(cell):
    stub = cell.stub
    reply = spawn(cell, 'cj-seat')
    assert reply['type'] == 'spawn.ok', reply
    seat = row(cell, 'cj-seat')
    binding = seat['observer_binding']['cursor']
    assert binding['model'] == 'auto' and len(stub.calls('create-chat')) == 1
    wait(lambda: PLAN in texts(cell, 'cj-seat'), what='plan notice')

    send(cell, 'cj-seat', 'hello alpha')
    wait(lambda: 'OK alpha' in texts(cell, 'cj-seat', 'ASSIST_TEXT'), what='first reply')
    send(cell, 'cj-seat', 'look [stub:tool]')
    wait(lambda: '**Cursor investigation workspace**' in texts(cell, 'cj-seat', 'ASSIST_TEXT'), what='tool reply')
    tool = [e for _, e in events(cell, 'cj-seat') if e.get('kind') in ('TOOL_USE', 'TOOL_RESULT')]
    uses = {e['raw']['tool_use_id'] for e in tool if e['kind'] == 'TOOL_USE'}
    results = {e['raw']['tool_use_id'] for e in tool if e['kind'] == 'TOOL_RESULT'}
    assert len(uses) == 3 and uses == results, 'each tool call is linked to its result'
    assert texts(cell, 'cj-seat', 'ASSIST_TEXT').count('**Cursor investigation workspace**') == 1
    wait(lambda: inspect_usage(cell, 'cj-seat')['tokens'] == plus(AUTO, TOOL), what='usage after two turns')
    usage = inspect_usage(cell, 'cj-seat')
    assert usage['provider'] == 'cursor'

    # W11: Stop through send.interrupt, with a queued message behind the running turn.
    send(cell, 'cj-seat', 'long [stub:slow]')
    child = wait(lambda: stub.calls('turn_child'), what='slow turn running')[0]
    turn = stub.calls('turn')[-1]
    send(cell, 'cj-seat', 'queued beta')
    stopped = rm.rpc(cell.daemon.url, {'type': 'send.interrupt', 'host': rm.LOCAL_HOST, 'session_name': 'cj-seat'})
    assert stopped['type'] == 'send.interrupt.ok' and stopped['interrupted'] is True, stopped
    wait(lambda: 'OK beta' in texts(cell, 'cj-seat', 'ASSIST_TEXT'), what='queued message answered')
    assert not pgid_alive(turn['pgid'])
    with pytest.raises(ProcessLookupError):
        os.kill(child['child_pid'], 0)
    assert texts(cell, 'cj-seat').count('Cursor turn interrupted') == 1
    assert stub.prompts()[-2:] == ['long [stub:slow]', 'queued beta'], 'queued message ran once, in order'
    assert texts(cell, 'cj-seat', 'USER').count('queued beta') == 1

    # W3: a plan refusal split across reads, and one paired with an error result.
    for marker in ('[stub:plan]', '[stub:plan-result]'):
        before = texts(cell, 'cj-seat').count(REFUSED)
        send(cell, 'cj-seat', f'refuse {marker}')
        wait(lambda: texts(cell, 'cj-seat').count(REFUSED) == before + 1, what=f'refusal notice for {marker}')
    send(cell, 'cj-seat', 'after gamma')
    wait(lambda: 'OK gamma' in texts(cell, 'cj-seat', 'ASSIST_TEXT'), what='turn after refusals')
    assert texts(cell, 'cj-seat').count(REFUSED) == 2
    assert 'Cursor turn failed' not in texts(cell, 'cj-seat')
    assert all('stub provider detail' not in json.dumps(e) for _, e in events(cell, 'cj-seat'))
    transcript = Path(row(cell, 'cj-seat')['observer_binding']['cursor']['jsonl_path']).read_text()
    assert 'stub provider detail' not in transcript, 'no provider text on disk for either refusal shape'
    totals = plus(AUTO, TOOL, AUTO, AUTO)  # alpha, tool, beta, gamma; refusals add nothing
    wait(lambda: inspect_usage(cell, 'cj-seat')['tokens'] == totals, what='usage after refusals')

    # W4: the same pane across a daemon restart on the same database.
    before_events = [event_id for event_id, _ in events(cell, 'cj-seat')]
    pane_before = cell.namespace.run('list-panes', '-t', '=cj-seat', '-F', '#{pane_id}|#{pane_pid}').stdout
    cell.daemon.stop(signal.SIGTERM)
    cell.daemon.start()
    after = row(cell, 'cj-seat')
    assert after['status'] == 'open'
    assert (after['session_generation'], after['claude_session_id']) == (seat['session_generation'], seat['claude_session_id'])
    assert cell.namespace.run('list-panes', '-t', '=cj-seat', '-F', '#{pane_id}|#{pane_pid}').stdout == pane_before
    assert inspect_usage(cell, 'cj-seat')['tokens'] == totals, 'restart replay counted nothing again'
    send(cell, 'cj-seat', 'restarted delta')
    wait(lambda: 'OK delta' in texts(cell, 'cj-seat', 'ASSIST_TEXT'), what='turn after restart')
    # W4 then W11: the restored seat still gets Ctrl-C, not Escape.
    send(cell, 'cj-seat', 'again [stub:slow]')
    wait(lambda: len(stub.calls('turn_child')) == 2, what='slow turn after restart')
    stopped = rm.rpc(cell.daemon.url, {'type': 'send.interrupt', 'host': rm.LOCAL_HOST, 'session_name': 'cj-seat'})
    assert stopped['type'] == 'send.interrupt.ok' and stopped['interrupted'] is True, stopped
    wait(lambda: texts(cell, 'cj-seat').count('Cursor turn interrupted') == 2, what='interrupt after restart')
    assert not pgid_alive(stub.calls('turn')[-1]['pgid'])
    ids = [event_id for event_id, _ in events(cell, 'cj-seat')]
    assert ids[:len(before_events)] == before_events, 'earlier events unchanged and in order'
    assert texts(cell, 'cj-seat').count(PLAN) == 1
    assert texts(cell, 'cj-seat').count(REFUSED) == 2
    assert texts(cell, 'cj-seat', 'ASSIST_TEXT').count('OK alpha') == 1
    wait(lambda: inspect_usage(cell, 'cj-seat')['tokens'] == plus(totals, AUTO), what='usage after restart')
    send(cell, 'cj-seat', 'final eta')
    wait(lambda: 'OK eta' in texts(cell, 'cj-seat', 'ASSIST_TEXT'), what='turn after the second Stop')


def test_refusals_reach_the_spawn_frame(cell):
    stub = cell.stub
    for state, code, sentence in [
        ({'signed_in': False}, 'cursor_not_authenticated',
         'Cursor is signed out on this machine. Sign in with the Cursor command line, then start again.'),
        ({'version': 'other'}, 'cursor_version_mismatch',
         'The Cursor release on this machine is not the one Pentacle is set to use.'),
        ({'status': 'bad'}, 'cursor_status_unreadable', 'Cursor did not answer the sign-in check. Try again in a minute.'),
        ({'create': 'bad'}, 'cursor_chat_create_failed', 'Cursor could not create a chat. Try again in a minute.'),
    ]:
        stub.state(**state)
        reply = spawn(cell, f'cj-refused-{code[7:15]}')
        assert (reply['type'], reply['error_code'], reply['error']) == ('spawn.error', code, sentence), reply
    assert not stub.calls('turn')


def orch(cell, *args, timeout=150, as_name=None):
    result = subprocess.run([sys.executable, '-m', 'agent_orch.cli', *args], env=rm.cli_env(cell, as_name),
                            cwd=cell.root, capture_output=True, text=True, timeout=timeout)
    return result.returncode, result.stdout, result.stderr


def close(cell, name):
    rc, out, err = orch(cell, 'close', '--operator-confirm', '--expected-generation',
                        row(cell, name)['session_generation'], '--timeout', '60', f'{rm.LOCAL_HOST}:{name}',
                        as_name=name)
    assert rc == 0, (out, err)
    wait(lambda: not cell.panes(name), what=f'{name} pane gone')


def resume(cell, session_id, *extra):
    return orch(cell, 'spawn', '--provider', 'cursor', '--resume', session_id, '--top-level', *extra)


def live_panes_on(cell, chat):
    rows = cell.sql("SELECT session_name, observer_binding FROM sessions WHERE status='open' AND provider='cursor'")
    return [r['session_name'] for r in rows
            if (json.loads(r['observer_binding'] or '{}').get('cursor') or {}).get('chat_id') == chat
            and cell.panes(r['session_name'])]


def test_resume_reopens_the_original_stream_and_chat(cell):
    stub = cell.stub
    for name in ('cj-a', 'cj-b'):
        assert spawn(cell, name)['type'] == 'spawn.ok'
    a = row(cell, 'cj-a')
    chat = a['observer_binding']['cursor']['chat_id']
    first_transcript = a['observer_binding']['cursor']['jsonl_path']
    send(cell, 'cj-a', 'remember epsilon')
    before = ['remember epsilon', 'OK epsilon', 'Worked for 1s']
    wait(lambda: shown(cell, 'cj-a') == [PLAN, *before], what='first turn with its summary')

    rc, out, err = resume(cell, a['claude_session_id'])
    assert rc != 0 and 'That Cursor chat is still open. Close it before resuming.' in out + err, (out, err)
    close(cell, 'cj-a')
    close(cell, 'cj-b')
    rc, out, err = resume(cell, a['claude_session_id'], '--cwd', str(cell.root))
    assert rc != 0 and 'A resumed Cursor chat keeps its original folder. Leave the folder option out.' in out + err
    rc, out, err = resume(cell, str(uuid.uuid4()))
    assert rc != 0 and 'No closed Cursor chat with that id is known here.' in out + err

    creates = len(stub.calls('create-chat'))
    rc, out, err = resume(cell, a['claude_session_id'])
    assert rc == 0, (out, err)
    key_a = next(line for line in err.splitlines() if line.startswith('spawn key:'))
    reopened = row(cell, 'cj-a')
    assert reopened['status'] == 'open' and json.loads(out)['stream_id'] == f'{rm.LOCAL_HOST}:cj-a'
    binding = reopened['observer_binding']['cursor']
    assert binding['chat_id'] == chat and binding['jsonl_path'] != first_transcript
    assert reopened['claude_session_id'] != a['claude_session_id']
    assert len(stub.calls('create-chat')) == creates, 'no new chat on resume'
    wait(lambda: shown(cell, 'cj-a') == [PLAN, *before, PLAN], what='the earlier turn, then one new plan notice')
    send(cell, 'cj-a', 'continue zeta')
    after = ['continue zeta', 'OK zeta', 'Worked for 1s']
    wait(lambda: shown(cell, 'cj-a') == [PLAN, *before, PLAN, *after], what='turn after resume, below the earlier one')
    assert inspect_usage(cell, 'cj-a')['tokens'] == AUTO, 'the earlier turn is not counted again'
    assert stub.calls('turn')[-1]['options']['--resume'] == chat
    assert live_panes_on(cell, chat) == ['cj-a']

    # A retry of the same resume returns the same seat under the same key.
    rc, out, err = resume(cell, a['claude_session_id'])
    assert rc == 0 and json.loads(out)['stream_id'] == f'{rm.LOCAL_HOST}:cj-a', (out, err)
    assert next(line for line in err.splitlines() if line.startswith('spawn key:')) == key_a
    assert live_panes_on(cell, chat) == ['cj-a']

    # Seat B's resume has its own key.
    b = row(cell, 'cj-b')
    rc, out, err = resume(cell, b['claude_session_id'])
    assert rc == 0, (out, err)
    assert next(line for line in err.splitlines() if line.startswith('spawn key:')) != key_a

    # Close and resume A again: the newest id works, the older one is no longer accepted.
    close(cell, 'cj-a')
    rc, out, err = resume(cell, a['claude_session_id'])
    assert rc != 0 and 'No closed Cursor chat with that id is known here.' in out + err
    rc, out, err = resume(cell, reopened['claude_session_id'])
    assert rc == 0, (out, err)
    assert row(cell, 'cj-a')['observer_binding']['cursor']['chat_id'] == chat
    assert live_panes_on(cell, chat) == ['cj-a']
    wait(lambda: shown(cell, 'cj-a') == [PLAN, *before, PLAN, *after, PLAN], what='both earlier turns once')
    assert len(stub.calls('create-chat')) == creates

    # A broken stored binding is refused as unknown, whatever shape it decodes to.
    close(cell, 'cj-b')
    b = row(cell, 'cj-b')
    bad_chat = {**b['observer_binding'], 'cursor': {**b['observer_binding']['cursor'], 'chat_id': 'not-a-uuid'}}
    import sqlite3
    for stored in ('{not json', json.dumps(['cursor', b['observer_binding']]), json.dumps('cursor'),
                   json.dumps({**b['observer_binding'], 'cursor': ['not', 'a', 'mapping']}), json.dumps(bad_chat)):
        conn = sqlite3.connect(cell.daemon.db, timeout=10)
        with conn:
            conn.execute('UPDATE sessions SET observer_binding=? WHERE host=? AND session_name=?',
                         (stored, rm.LOCAL_HOST, 'cj-b'))
        conn.close()
        rc, out, err = resume(cell, b['claude_session_id'])
        assert rc != 0 and 'No closed Cursor chat with that id is known here.' in out + err, (stored, out, err)
        assert 'cursor_resume_not_found' in out + err, (stored, out, err)


def test_urgent_message_arrives_whole(cell):
    assert spawn(cell, 'cj-urgent')['type'] == 'spawn.ok'
    message = 'urgent alpha\nsecond line'
    send(cell, 'cj-urgent', message, urgent=True)
    wait(cell.stub.prompts, what='first turn')
    send(cell, 'cj-urgent', 'after it')
    wait(lambda: 'after it' in cell.stub.prompts(), what='next turn')
    # Only the first message of a new chat carries the launch text, and the chat shows it as it was sent.
    assert cell.stub.prompts() == [launch.VISIBLE_SESSION_METADATA_INSTRUCTION + '\n\n' + message, 'after it']
    assert message in texts(cell, 'cj-urgent')


def test_cursor_turn_end_closes_the_seat_and_shows_it_working(cell):
    stub = cell.stub
    rm.seed_seats(cell, 'boss')
    boss = f'{rm.LOCAL_HOST}:boss'

    def seat(name):
        reply = spawn(cell, name, parent_stream_id=boss, from_stream_id=boss,
                      stream_token=rm.token_file(cell, 'boss').read_text(encoding='utf-8').strip())
        assert reply['type'] == 'spawn.ok', reply

    def ask(name, text):
        reply = _operator_send(cell, cell.credential, text, f'ask-{uuid.uuid4().hex[:8]}', name)
        assert reply['delivery'] == 'landed', reply

    def close_code(name):
        reply = _cli(cell, 'boss', 'close', f'{rm.LOCAL_HOST}:{name}')
        return reply.get('error_code') or reply['type']

    # A slow turn: working, and neither it nor a queued message lets the seat close.
    seat('cj-stopped')
    assert not inspect(cell, 'cj-stopped')['working']
    ask('cj-stopped', 'long [stub:slow]')
    wait(lambda: stub.calls('turn_child'), what='slow turn running')
    seen = {'working in a turn': bool(rm.wait_for(lambda: inspect(cell, 'cj-stopped')['working'], timeout=20, interval=.5)),
            'close in a turn': close_code('cj-stopped') in ('operator_waiting', 'session_working')}
    ask('cj-stopped', 'queued [stub:slow]')
    seen['close with a queued message'] = close_code('cj-stopped') in ('operator_waiting', 'session_working')
    for turn in (1, 2):
        wait(lambda: len(stub.calls('turn_child')) == turn, what=f'slow turn {turn}')
        rm.rpc(cell.daemon.url, {'type': 'send.interrupt', 'host': rm.LOCAL_HOST, 'session_name': 'cj-stopped'})
        wait(lambda: texts(cell, 'cj-stopped').count('Cursor turn interrupted') == turn, what=f'stop {turn}')
    wait(lambda: not inspect(cell, 'cj-stopped')['working'], what='idle after Stop')

    ended = ('cj-answered', 'cj-refused', 'cj-failed', 'cj-no-result', 'cj-silent', 'cj-mismatch')
    for name, prompt, end in [('cj-answered', 'hello alpha', 'OK alpha'), ('cj-refused', 'x [stub:plan]', REFUSED),
                              ('cj-failed', 'x [stub:error]', 'Cursor turn failed'),
                              ('cj-no-result', 'x [stub:no-result]', 'Cursor turn failed'),
                              ('cj-silent', 'x [stub:silent]', 'Cursor turn failed'),
                              ('cj-mismatch', 'x [stub:mismatch]', 'Cursor chat identity mismatch')]:
        seat(name)
        ask(name, prompt)
        seen[f'{name} says how it ended'] = bool(rm.wait_for(lambda: texts(cell, name).count(end) == 1, timeout=10, interval=.2))
        wait(lambda: 'Working (' not in cell.namespace.run('capture-pane', '-p', '-t', f'={name}:').stdout
             and not inspect(cell, name)['working'], what=f'{name} idle')

    seen['one summary'] = bool(rm.wait_for(lambda: [e['raw'].get('subtype') for _, e in events(cell, 'cj-answered')].count(
        'turn-summary') == 1, timeout=5, interval=.2))
    answered = [e for _, e in events(cell, 'cj-answered')]
    stamps = [e['timestamp'] for e in answered]
    seen['every row has its time, in order'] = all(stamps) and stamps == sorted(stamps)
    seen['one USER row each'] = all(len(texts(cell, name, 'USER')) == 1 for name in ended)
    seen['usage of one turn'] = inspect_usage(cell, 'cj-answered')['tokens'] == AUTO
    for name in ('cj-stopped', *ended):
        seen[f'close {name}'] = close_code(name) == 'close.ok'
    assert [what for what, holds in seen.items() if not holds] == []
