"""Report protocol over real sockets and agent-orch. Only the recipient is synthetic."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import sqlite3
import shutil
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest
from websockets.sync.client import connect
from websockets.exceptions import ConnectionClosed
from _shared import operator_auth
from _shared.asset_schema import validate_asset_payload
from test_typed_question_cards import _ask

SERVICE = Path(__file__).resolve().parents[2]
FIXTURES = SERVICE / 'tests/fixtures/reports'
OWNER, MATE, OTHER = 'fixture:v2-test', 'fixture:mate', 'fixture:other'
SPEC = 'spec_demo__report'


def fixture_doc(name='all-options', version=2):
    return json.loads((FIXTURES / f'{name}.v{version}.json').read_text())


class Client:
    def __init__(self, root):
        self.root = root
        self.sockets = {}
        self.proc = None
        self.env = dict(TEST_SEED=uuid.uuid4().hex, HOME=str(root), PATH=os.environ['PATH'], PYTHONDONTWRITEBYTECODE='1',
                        PYTHONPATH=os.pathsep.join(map(str, [SERVICE, SERVICE.parent, SERVICE / 'tests',
                                                            SERVICE.parent / 'agent-orch'])),
                        PENTACLE_HOST_ID='fixture', AGENT_ORCH_RUNTIME_DIR=str(root / 'runtime'))

    def start(self, enabled=True):
        self.stop()
        env = self.env.copy()
        if enabled is not None:
            env['PENTACLE_REPORT_SCHEMA_2'] = '1' if enabled else '0'
        self.proc = subprocess.Popen([sys.executable, SERVICE / 'tests/helpers/report_process.py', self.root],
                                     env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.connection = json.loads(self.proc.stdout.readline())
        self.url = f"ws://127.0.0.1:{self.connection['port']}"

    def control(self, command):
        print(command, file=self.proc.stdin, flush=True)
        return json.loads(self.proc.stdout.readline())

    def stop(self):
        for ws in self.sockets.values():
            ws.close()
        self.sockets.clear()
        if self.proc and self.proc.poll() is None:
            try:
                print('stop', file=self.proc.stdin, flush=True)
                assert self.proc.wait(timeout=10) == 0
            finally:
                if self.proc.poll() is None:
                    self.proc.kill()
                    self.proc.wait()

    def socket(self, actor):
        if actor in self.sockets:
            return self.sockets[actor]
        ws = self.sockets[actor] = connect(self.url, max_size=4 << 20)
        welcome = json.loads(ws.recv(timeout=5))
        if actor in ('operator', 'second'):
            identity = operator_auth.decode_envelope(self.connection['credential'])
            cid, kind = identity['credential_id'], identity['client_kind']
            proof = operator_auth.make_proof(identity['proof_key'], welcome['auth']['operator']['nonce'], cid, kind)
            auth = dict(client=kind, auth_v2=dict(scheme=operator_auth.AUTH_SCHEME, credential_id=cid, proof=proof))
        else:
            auth = dict(client='agent-orch', from_stream_id=actor, stream_token=self.connection['tokens'][actor])
        ws.send(json.dumps(dict(type='hello', subscribe=dict(snapshot=False, mode='rpc'), **auth)))
        assert json.loads(ws.recv(timeout=5))['type'] == 'ready'
        return ws

    def rpc(self, verb, *, actor='operator', error=None, **fields):
        ws = self.socket(actor)
        rid = uuid.uuid4().hex
        if verb.startswith('asset.'):
            fields.setdefault('asset_id', 'plan')
            if 'host' not in fields:
                fields.setdefault('stream_id', OWNER)
        ws.send(json.dumps(dict(type=verb, request_id=rid, **fields)))
        while True:
            result = json.loads(ws.recv(timeout=10))
            if result.get('request_id') == rid:
                break
        if error == "*":
            return result
        if error:
            assert result.get('error_code') == error, result
        else:
            assert result['type'] == verb + '.ok', result
        return result

    def publish(self, doc=None, actor=OWNER, **fields):
        return self.rpc('asset.publish', actor=actor, stream_id=actor, spec_id=SPEC, title='Capacity',
                        content_type='report', body=json.dumps(doc if doc is not None else fixture_doc()), **fields)

    def write(self, verb, rev=1, **fields):
        return self.rpc('asset.' + verb, expected_revision=rev, **fields)

    def accept(self, sid='pool', **fields):
        return self.write('section.accept', section_id=sid, accepted=True, **fields)

    def add(self, cid, sid='pool', **fields):
        return self.write('comment.add', comment_id=cid, section_id=sid, body='note ' + cid, **fields)

    def reply(self, cid, actor=MATE, **fields):
        return self.rpc('asset.comment.add', actor=actor, parent_comment_id=cid, body='answer', **fields)

    def submit(self, uid='submit', qid='q1', **fields):
        return self.write('review.submit', question_id=qid, submit_id=uid, **fields)

    def author(self):
        return json.loads(self.cli('review', 'plan', '--json'))

    def state(self, qid='q1'):
        return self.rpc('prompt.status', question_id=qid)['question']['state']

    def get(self, **fields):
        return self.rpc('asset.get', report_schema=2, client_name='phone', client_build='123', **fields)

    def ask(self, revision=1, qid='q1', asset_id='plan'):
        case = json.loads((FIXTURES.parent / 'typed_cards_report_v1.json').read_text())['cards'][0]
        case['card']['report'].update(asset_id=asset_id, stream_id=OWNER, revision=revision)
        request = _ask(case, qid, producer=OWNER)
        reply = self.rpc('prompt.ask', actor=OWNER, from_stream_id=OWNER,
                         envelope=request['envelope'], actions=request['actions'])
        return reply['question']['notification_id']

    def cli(self, *args, actor=OWNER, code=0):
        env = dict(self.env, AGENT_ORCH_STREAM_ID=actor, AGENT_ORCH_STREAM_TOKEN=self.connection['tokens'][actor],
                   AGENT_ORCH_WS_URL=self.url)
        installed = Path(sys.executable).with_name('agent-orch')
        cmd = [installed] if installed.exists() else [sys.executable, '-m', 'agent_orch.cli']
        result = subprocess.run([*cmd, 'asset', *args], env=env, text=True, capture_output=True, timeout=15)
        assert result.returncode == code, result.stdout + result.stderr
        return result.stdout.strip()


@pytest.fixture
def c(tmp_path):
    client = Client(tmp_path)
    try:
        client.start()
        yield client
    finally:
        client.stop()


@pytest.mark.parametrize("enabled", [None, True])
def test_a1_fixtures(c, enabled):
    c.start(enabled=enabled)
    paths = sorted(FIXTURES.glob('*.v2.json'))
    assert len(paths) >= 17
    for path in paths:
        doc = json.loads(path.read_text())
        # These are independent reports, not revisions of the same section.
        aid = path.name.split('.')[0]
        c.publish(doc, asset_id=aid)
        assert json.loads(c.get(asset_id=aid)['asset']['body']) == doc
        old = c.rpc('asset.get', asset_id=aid)
        assert old['body_projected'] is True
        legacy = json.loads(validate_asset_payload('report', old['asset']['body']))
        assert legacy['schema_version'] == 1
        assert legacy == fixture_doc(aid, 1)
        assert [b['id'] for s in legacy['sections'] for b in s['blocks']] == [
            b['id'] for b in doc.get('intro', []) + [b for s in doc['sections'] for b in s['blocks']]]


def report(*marked):
    doc = fixture_doc()
    doc['sections'][0]['needs_decision'] = 'pool' in marked
    doc['sections'].extend(dict(id=s, title=s, blocks=[], needs_decision=True) for s in marked if s != 'pool')
    return doc


def test_a1_limits(c):
    # Dot paths are relative to the all-options body. Always publish replacements
    # marked for decision so a changed-section failure cannot satisfy this oracle.
    def check(path, value, valid=False, base=None):
        doc = deepcopy(base or fixture_doc())
        node, location = doc, '$'
        for key in path.split('.'):
            parent = node
            if key.isdigit():
                key = int(key)
                location += f'[{key}]'
            else:
                location += '.' + key
            node = parent[key] if isinstance(parent, list) else parent.get(key)
        parent[key] = value
        if valid:
            c.publish(doc)
        else:
            msg = c.publish(doc, error='asset_invalid')['message']
            assert location in msg or (location.rsplit('.', 1)[0] in msg and 'unknown keys: ' + str(key) in msg), msg

    section = 'sections.0.'
    block = section + 'blocks.'
    for path, limit in [('summary', 160), ('group', 40), ('tag', 16), ('detail', 48),
                        ('blocks.0.title', 80), ('blocks.0.unit', 8), ('blocks.0.labels.0', 16),
                        ('blocks.0.series.0.name', 24), ('blocks.0.marks.0.text', 40),
                        ('blocks.1.rows.0.label', 40), ('blocks.2.parts.0.label', 24),
                        ('blocks.3.label', 24), ('blocks.3.from', 160), ('blocks.3.to', 160),
                        ('blocks.4.rows.0.label', 24), ('blocks.5.rows.0.3.text', 16),
                        ('intro.0.items.0.label', 60), ('intro.0.items.0.value', 12), ('intro.0.items.0.delta', 8)]:
        path = path if path.startswith('intro') else section + path
        for n in (1, limit):
            check(path, ' ' + '💡' * n + ' ', True)
        for bad in (' ', 'a' * (limit + 1), 1):
            check(path, bad)
    for path, low, high, sample in [
            ('intro.0.items', 1, 6, dict(label='a', value='b')),
            (block + '0.series', 1, 4, dict(name='a', values=[0, 1])),
            (block + '0.marks', 0, 2, dict(at=0, text='a')),
            (block + '1.rows', 1, 12, dict(label='a', value=0)),
            (block + '2.parts', 2, 6, dict(label='a', value=1)),
            (block + '4.rows', 1, 12, dict(label='a', runs=[]))]:
        check(path, {}, False)
        for n in {0, low, high, high + 1}:
            check(path, [sample] * n, low <= n <= high)
    for n in (1, 2, 24, 25):
        doc = fixture_doc()
        doc['sections'][0]['blocks'][0]['series'][0]['values'] = [0] * n
        check(block + '0.labels', ['x'] * n, 2 <= n <= 24, doc)
    for path, low, high in [('0.series.0.values.0', -1e12, 1e12), ('0.marks.0.at', 0, 1),
                            ('1.rows.0.value', 0, 1e12), ('2.parts.0.value', 0, 1e12),
                            ('5.rows.0.1', -1e12, 1e12), ('5.rows.0.2', 0, 1e12)]:
        for value in (low, high):
            check(block + path, value, True)
        for value in (low - 1, high + 1, '1', True, float('inf'), float('nan')):
            check(block + path, value)
    for path, value in [('title', ''), ('intro', {}), ('sections', None), (section + 'title', ' '),
                        (section + 'status', 'reference'), (section + 'id', 'intro'),
                        (section + 'needs_decision', 1), (section + 'tone', 'bad'), (section + 'blocks', {}),
                        ('intro.0.id', 'intro'), ('intro.0.section_id', 'x'), ('intro.0.items.0.delta_tone', 'x'),
                        (block + '0.id', 'totals'), (block + '0.section_id', 'intro'), (block + '0.kind', 'pie'),
                        (block + '0.series.0.values', [1]), (block + '0.marks.0.extra', 1),
                        (block + '1.show_percent', 'yes'), (block + '2.parts', [dict(label='x', value=0)] * 2),
                        (block + '4.rows.0.runs', None), (block + '5.column_types', ['text']),
                        (block + '5.column_types.0', 'x'), (block + '5.rows.0', []),
                        (block + '5.rows.0.0', None), (block + '5.rows.0.3.tone', 'bad')]:
        check(path, value)
    for field in ['tone', 'detail']:
        doc = fixture_doc()
        for k in ['tone', 'detail', 'tag']:
            doc['sections'][0].pop(k)
        check(section + field, 'plain', base=doc)
    doc = fixture_doc()
    del doc['intro'][0]['items'][0]['delta']
    check('intro.0.items.0.delta_tone', 'up', base=doc)
    check('sections', [], base=fixture_doc('para'))
    check('intro.0.section_id', 'intro', True)
    c.publish({'schema_version': 2, 'title': 'Minimal', 'sections': [dict(id='empty', title='X', blocks=[])]})
    c.publish(dict(fixture_doc(), title='x' * (1 << 20)), error='asset_body_too_large')


# Installed phone build be9293a76fca1f4870e2a5f4f6e59276b9f56777, src/services/pentacleAssets.ts.
PHONE = dict(section_id='intro', block_id='p', excerpt='Review west', body='phone')
DESKTOP_EDIT = dict(comment_id='c', body='edited')  # main/chat_stream_client.js assetCommentEdit


def legacy_doc():
    doc = fixture_doc('para', 1)
    doc['sections'][0]['id'] = 'intro'
    return doc


def test_a2_versions(c):
    doc = fixture_doc('para', 1)
    c.publish(doc)
    c.rpc('asset.comment.add', section_id='pool', block_id='p', body='old')
    c.publish(report())
    before = c.get()
    assert before['review']['comments'] == [] and before['asset']['revision'] == 2
    c.publish(doc, error='report_schema_downgrade')
    assert c.get()['asset'] == before['asset']


def test_a3_changes(c):
    doc = report('pool', 'keep')
    c.publish(doc)
    c.ask()
    c.add('c')
    c.accept()
    before = c.get()
    for key in ('title', 'summary', 'group', 'tag', 'tone', 'detail', 'blocks'):
        update = deepcopy(doc)
        update['sections'][0].update(needs_decision=False, **{key: [] if key == 'blocks' else
                                                            'add' if key == 'tone' else 'different'})
        update['sections'][1].update(needs_decision=False, title='changed')
        assert c.publish(update, actor=MATE, error='report_changed_unmarked')['section_ids'] == ['pool', 'keep']
        assert c.get()['review'] == before['review'] and c.get()['asset'] == before['asset']
        assert c.state() == 'open'
    doc['sections'][0]['needs_decision'] = False
    c.publish(doc)
    doc['sections'].reverse()
    c.publish(doc)
    doc['sections'].pop(0)
    c.publish(doc)
    doc['sections'].append(dict(id='new', title='New', blocks=[]))
    c.publish(doc)
    doc['title'] = 'Plan'
    c.publish(doc)
    doc['intro'] = []
    c.publish(doc)
    doc['sections'][0]['blocks'][-1]['rows'][0][3]['tone'] = 'plain'
    doc['sections'][0]['needs_decision'] = True
    c.publish(doc)
    del doc['sections'][0]['blocks'][-1]['rows'][0][3]['tone']
    doc['sections'][0]['needs_decision'] = False
    assert c.publish(doc, actor=MATE)['asset']['revision'] == 9


@pytest.mark.parametrize("bad", ["", "unexpected"])
def test_damaged_schema_switch_keeps_legacy_publication(c, bad):
    c.env["PENTACLE_REPORT_SCHEMA_2"] = bad
    c.start(enabled=None)
    c.publish(error='report_schema_off')
    c.publish(legacy_doc(), asset_id='legacy')


def test_a4_cap_and_switch(c):
    c.start(enabled=False)
    c.publish(error='report_schema_off')
    c.publish(legacy_doc(), asset_id='legacy')
    c.get(asset_id='legacy')
    assert "report_schema=2 client_name='phone' client_build='123'" in (c.root / 'asset.log').read_text()
    c.start()
    doc = fixture_doc('cell-number')
    table = doc['sections'][0]['blocks'][0]
    table.update(columns=['x'] * 16, column_types=['number'] * 16, rows=[[0] * 16] * 1000)
    legacy = fixture_doc('cell-number', 1)
    legacy['sections'][0]['blocks'][0].update(columns=['x'] * 16, rows=[[['0']] * 16] * 1000)
    # Fit the projected form to the exact default cap using the shared title.
    size = len((json.dumps(legacy, indent=2, sort_keys=True) + '\n').encode())
    doc['title'] += 'x' * ((1 << 20) - size)
    assert len(validate_asset_payload('report', doc).encode()) < 1 << 20
    c.publish(dict(doc, title=doc['title'] + 'x'), error='report_projection_too_large')
    assert c.publish(doc)['body_projected']
    assert len(c.rpc('asset.get')['asset']['body'].encode()) == 1 << 20
    assert json.loads(c.get()['asset']['body']) == doc
    c.publish(report('pool'), asset_id='switch')
    c.ask(asset_id='switch')
    c.start(enabled=False)
    c.publish(error='report_schema_off')
    assert c.rpc('asset.get', asset_id='switch')['body_projected']
    assert c.get(asset_id='switch')['review']['left'] == 1
    c.accept(asset_id='switch')
    assert c.submit(asset_id='switch')['outcome'] == 'accept'


def test_a5_roles_and_identity(c):
    c.publish(report('pool', 'hold'))
    c.ask()
    for actor in (OWNER, MATE):
        c.accept(actor=actor, error='review_operator_only')
        c.add('forged', actor=actor, author='operator', error='review_operator_only')
        c.submit(actor=actor, error='review_operator_only')
    c.get(actor=OTHER, error='asset_unauthorized')
    c.rpc('asset.review.get', actor=OTHER, error='asset_unauthorized')
    c.accept('intro', error='comment_anchor_invalid')
    c.write('section.accept', section_id='pool', accepted=1, error='asset_invalid')
    c.accept('missing', error='comment_anchor_invalid')
    for anchor in [dict(section_id='none'), dict(section_id='intro', block_id='rates'),
                   dict(section_id='pool', part=0), dict(section_id='pool', block_id='trend', part=0),
                   *[dict(section_id='pool', block_id='rates', part=n) for n in (-1, True, 2, '0')]]:
        c.write('comment.add', body='invalid', error='comment_anchor_invalid', **anchor)
    c.add('draft', author=MATE, from_stream_id=MATE, block_id='rates', part=0, excerpt='spoof')
    first = c.get()['review']
    entry = first['comments'][0]
    assert entry['author'] == 'operator' and entry['excerpt'] == 'East | 42 | 6 | Busy'
    assert c.add('draft', block_id='rates', part=0)['comment']['created_at'] == entry['created_at']
    c.add('draft', error='comment_id_taken')
    c.write('comment.add', section_id='pool', block_id='rates', part=0, comment_id='draft',
            body='other words', error='comment_id_taken')
    assert not c.author()['comments']
    assert json.loads(c.cli('comments', 'plan')) == []
    assert not c.rpc('asset.comments.list', actor=OWNER)['comments']
    for actor, error in (('operator', 'comment_unsent'), (MATE, 'comment_not_found')):
        denied = c.write('comment.resolve', actor=actor, comment_id='draft', error=error)
        assert 'note draft' not in str(denied)
    c.reply('draft', error='comment_parent_invalid')
    assert c.get()['review'] == first
    c.rpc('asset.comment.add', actor=MATE, parent_comment_id='draft', body='other', error='comment_parent_invalid')
    c.write('comment.edit', comment_id='draft', body='edited')
    c.write('comment.delete', comment_id='draft')
    c.add('sent')
    c.submit()
    c.publish(asset_id='other')
    c.reply('sent', asset_id='other', error='comment_parent_invalid')
    c.rpc('asset.comment.resolve', actor=MATE, asset_id='other', comment_id='sent', error='comment_not_found')
    c.ask(asset_id='other', qid='q-other')
    c.add('sent', asset_id='other', error='comment_id_taken')
    reply = c.reply('sent', comment_id='agent', author='operator')['comment']
    assert reply['author'] == MATE and reply['sent_revision'] == 1
    c.reply('agent', error='comment_parent_invalid')
    c.rpc('asset.comment.resolve', actor=MATE, comment_id='agent', error='comment_parent_invalid')
    for verb in ('comment.edit', 'comment.delete'):
        for actor, cid, error in [(MATE, 'sent', 'comment_not_yours'), (MATE, 'agent', 'comment_sent'),
                                  ('operator', 'sent', 'comment_sent')]:
            c.write(verb, actor=actor, comment_id=cid, body='change', error=error)
    response = c.rpc('asset.comment.resolve', actor=MATE, comment_id='sent', resolved_by='operator')
    assert response['comment']['resolved_by'] == MATE
    c.reply('sent', error='comment_parent_invalid')
    c.write('comment.resolve', comment_id='sent', resolved=False)
    c.reply('sent', actor='operator', expected_revision=1, comment_id='mine')
    c.write('comment.edit', comment_id='mine', body='private')
    assert 'private' not in str(c.reply('sent'))
    assert 'private' not in str(c.author())
    c.sockets.pop('operator').close()
    thread = c.get()['review']['comments'][0]
    assert thread['sent_revision'] == 1
    assert [e['sent_revision'] for e in thread['replies']] == [1, None, 1]
    c.write('comment.delete', comment_id='mine')
    assert 'private' not in str(c.get()['review'])


def test_a6_revision_and_card(c):
    doc = report('pool', 'hold')
    c.publish(doc)
    c.ask()
    c.add('c')
    c.submit()
    c.publish(doc)
    before = c.get()
    assert before['review']['comments'][0]['comment_id'] == 'c'
    writes = [('section.accept', dict(section_id='pool', accepted=True)),
              ('comment.add', dict(section_id='pool', block_id='rates', excerpt='east', body='words')),
              ('comment.add', dict(parent_comment_id='c', body='reply')), ('comment.edit', DESKTOP_EDIT),
              ('comment.delete', dict(comment_id='c')), ('comment.resolve', dict(comment_id='c')),
              ('review.submit', dict(question_id='q1', submit_id='again'))]
    for verb, payload in writes:
        c.write(verb, rev=2, **payload, error='report_card_missing')
    c.ask(2, 'q2')
    for verb, payload in writes:
        c.write(verb, rev=1, error='report_stale', **payload)
        c.rpc('asset.' + verb, spec_id=SPEC, error='report_needs_new_client', **payload)
    c.rpc('asset.comments.send_to_chat', spec_id=SPEC, error='report_needs_new_client')
    c.rpc('asset.review.set', review_status='approved', error='report_needs_new_client')
    assert c.get()['asset'] == before['asset'] and c.get()['review'] == before['review']
    assert c.state('q2') == 'open'
    assert all('[notification.superseded]' in line or '[report.submitted]' in line for line in c.control('drain'))


def test_a7_states(c):
    doc = report('pool', 'hold')
    doc['sections'].append(dict(id='extra', title='Extra', blocks=[]))
    c.publish(doc)
    c.ask()

    def check(states, author):
        view = c.get()['review']
        assert view['asked'] == [dict(section_id=k, state=v) for k, v in states.items()]
        assert view['left'] == list(states.values()).count('open')
        assert c.author()['needs_operator'] == author

    both = ['pool', 'hold']
    initial = dict(pool='open', hold='open')
    check(initial, both)
    c.accept()
    c.accept()
    check(dict(pool='accepted', hold='open'), both)
    c.write('section.accept', section_id='pool', accepted=False)
    c.add('removed')
    check(dict(pool='commented', hold='open'), both)
    c.write('comment.delete', comment_id='removed')
    check(initial, both)
    for cid, section in [('a', 'pool'), ('b', 'extra'), ('i', 'intro')]:
        c.add(cid, section)
    c.submit('one')
    check(dict(pool='commented', hold='open'), ['hold'])
    c.reply('a')
    c.reply('a')
    c.reply('b')
    c.reply('i')
    check(dict(intro='open', pool='open', hold='open', extra='open'), ['intro', *both, 'extra'])
    c.write('comment.resolve', comment_id='b')
    c.write('comment.resolve', comment_id='i')
    c.reply('a', actor='operator', expected_revision=1)
    cleared = dict(intro='commented', pool='commented', hold='open', extra='commented')
    check(cleared, both)
    c.submit('two')
    check(cleared, ['hold'])
    c.reply('a')
    c.write('comment.resolve', comment_id='a')
    check(cleared, ['hold'])
    c.write('comment.resolve', comment_id='a', resolved=False)
    c.reply('a', actor='operator', expected_revision=1)
    c.add('past', 'extra')
    c.submit('three')
    c.publish(doc)
    c.ask(2, 'q2')
    check(initial, both)
    c.reply('a')
    c.write('comment.resolve', rev=2, comment_id='a')
    check(initial, both)
    c.reply('past')
    check(dict(**initial, extra='open'), [*both, 'extra'])
    c.write('comment.resolve', rev=2, comment_id='past')
    check(dict(**initial, extra='done'), both)
    c.add('carry', rev=2)
    c.publish(doc)
    c.ask(3, 'q3')
    check(dict(pool='commented', hold='open'), both)
    c.accept(rev=3)
    c.submit('four', 'q3', rev=3)
    check(dict(pool='accepted', hold='open'), ['hold'])
    c.write('section.accept', rev=3, section_id='pool', accepted=False, error='accept_sent')


def test_a7_resolved_with_draft(c):
    doc = report('pool', 'hold')
    c.publish(doc)
    c.ask()
    c.add('c')
    c.submit('one')
    for rev in [1, 2]:
        c.reply('c')
        c.reply('c', actor='operator', expected_revision=1)
        c.rpc('asset.comment.resolve', actor=MATE, comment_id='c')
        if rev == 2:
            c.publish(doc)
            c.ask(2, 'q2')
        assert c.get()['review']['comments'][0]['replies'][-1]['sent_revision'] is None
        assert c.author()['comments'] == []
        assert c.submit(f'reply-{rev}', f'q{rev}', rev=rev)['comments'] == 1
        thread = c.author()['comments'][0]
        assert thread['waits_on'] == 'author' and thread['replies'][-1]['sent_revision'] == rev


def test_a8_submit(c):
    doc = report('pool', 'hold')
    c.publish(doc)
    nid = c.ask()
    c.submit(error='report_nothing_unsent')
    c.accept()
    c.add('c')
    before = c.get()['review']
    c.submit(qid='other', error='report_card_missing')
    c.submit(source_message_id='unverified', error='answer_source_unverified')
    assert c.get()['review'] == before
    first = c.submit()
    assert (first['accepted'], first['comments'], first['left'], first['outcome']) == (1, 1, 1, 'partial')
    assert c.submit()['outcome'] == 'partial' and c.state() == 'open'
    for override in (dict(asset_id='foreign'), dict(rev=2), dict(qid='wrong')):
        c.submit(error='submit_id_conflict', **override)
    lines = c.control('drain')
    assert len(lines) == 1
    assert lines[0].splitlines()[-1] == (f'[report.submitted] notification_id={nid} asset_id=plan '
                                         'revision=1 accepted=1 comments=1 left=1')
    c.accept('hold')
    assert c.submit('final')['outcome'] == 'feedback'
    assert c.submit('final')['outcome'] == 'feedback'
    assert c.state() != 'open'
    assert c.author()['accepted'] == ['pool', 'hold']
    lines = c.control('drain')
    assert len(lines) == 2 and 'answer=feedback\ncustom_text=1 comment' in lines[-1]
    c.publish(doc)
    assert c.submit('final')['outcome'] == 'feedback'
    c.submit('late', error='report_stale')
    c.ask(2, 'q2')
    c.write('comment.resolve', rev=2, comment_id='c')
    c.accept(rev=2)
    c.accept('hold', rev=2)
    assert c.submit('accept', 'q2', rev=2)['outcome'] == 'accept'
    c.publish(report())
    c.ask(3, 'q3')
    done = c.submit('done', 'q3', rev=3)
    assert (done['left'], done['comments'], done['accepted'], done['outcome']) == (0, 0, 0, 'accept')
    assert len([p for p in c.control('drain') if 'answer=accept' in p]) == 2


def test_a8_pending_final_fences_late_comment(c):
    c.publish(report('pool'))
    c.ask()
    c.accept()
    assert c.control('defer')
    assert c.submit('original')['outcome'] == 'accept'
    assert c.state() == 'open'

    c.add('late-feedback', error='report_card_missing')
    assert c.state() == 'answered'
    with sqlite3.connect(c.root / 'assets.db') as db:
        assert not db.execute("SELECT 1 FROM asset_comments WHERE comment_id='late-feedback'").fetchone()


def test_a8_replay_by_session(c):
    c.publish(report('pool'))
    c.ask()
    c.accept()
    first = c.submit()
    c.publish(report('pool'))
    retry = c.submit(host='fixture', session_name='v2-test')
    assert retry == dict(first, request_id=retry['request_id'])
    c.submit(host='fixture', session_name='mate', error='submit_id_conflict')
    assert len([p for p in c.control('drain') if 'answer=accept' in p]) == 1


def test_a8_permanent_delivery_error(c):
    def delivery():
        with sqlite3.connect(c.root / 'assets.db') as db:
            return db.execute("SELECT delivery, failures FROM report_submits").fetchone()

    fault = c.root / 'fail-final'
    fault.write_text('transient')
    c.start()
    c.publish(report('pool'))
    c.ask()
    c.accept()
    c.add('c')
    c.submit(error='asset_store_not_ready')
    assert delivery() == ('pending', 0)
    fault.write_text('permanent')
    c.rpc('prompt.answer', question_id='q1', selections=['accept'], error='report_unsent_pending')
    assert delivery() == ('pending', 1)
    c.start()  # Second failure on startup. The third must release this row.
    assert delivery() == ('pending', 2)
    c.reply('c')
    assert delivery() == ('failed', 3)
    assert 'final Submit delivery failed' in (c.root / 'asset.log').read_text()
    review = c.author()
    assert review['accepted'] == ['pool'] and review['comments'][0]['comment_id'] == 'c'
    c.rpc('prompt.answer', question_id='q1', selections=['accept'])
    assert c.state() != 'open'
    assert len([p for p in c.control('drain') if 'answer=accept' in p]) == 1


def test_a8_concurrent_and_recovery(c):
    c.publish(report('pool', 'hold'))
    c.ask()
    c.socket('second')
    for sid, code in [('pool', 'report_nothing_unsent'), ('hold', 'report_card_missing')]:
        c.accept(sid)
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda actor: c.submit(sid + actor, actor=actor, error='*'),
                                    ['operator', 'second']))
        assert sum(r['type'] == 'asset.review.submit.ok' for r in replies) == 1
        assert [r['error_code'] for r in replies if 'error_code' in r] == [code]
    assert len(c.control('drain')) == 2
    c.publish(report('pool', 'hold'))
    c.ask(2, 'q2')
    for sid, marker in [('pool', '[report.submitted]'), ('hold', 'answer=accept')]:
        c.accept(sid, rev=2)
        c.control('crash')
        with pytest.raises(ConnectionClosed):
            c.submit(sid, 'q2', rev=2)
        assert c.proc.wait(timeout=5) == 73
        c.start()
        assert c.submit(sid, 'q2', rev=2)['accepted'] == 1
        pastes = c.control('drain')
        assert len(pastes) == 1 and marker in pastes[0]
        assert c.control('drain') == pastes
    c.start()
    assert not c.control('drain')


def test_a8_pending_notice_survives_publication(c):
    c.publish(report('pool', 'hold'))
    c.ask()
    c.accept()
    c.control('defer')
    c.submit()
    c.publish(report('pool', 'hold'))
    c.ask(2, 'q2')
    c.accept(rev=2)
    pending = [p for p in c.control('drain') if '[report.submitted]' in p]
    assert len(pending) == 1 and 'revision=1 accepted=1' in pending[0]


def test_a9_answers(c):
    for name, args in [('accept', dict(selections=['accept'])),
                       ('reject', dict(selections=['reject'], custom_text='why')),
                       ('feedback', dict(selections=['feedback'], custom_text='words')),
                       ('text', dict(text='written answer')), ('voice', dict(text='spoken answer'))]:
        for mode in ('clean', 'draft', 'pending'):
            qid = name + '-' + mode
            c.publish(report('pool'), asset_id=qid)
            nid = c.ask(1, qid, qid)
            if name == 'voice':
                c.control(f'voice {qid} {nid}')
                verb, route = 'voice_answer.answer', dict(actor=MATE, recording_id=qid, question_id=qid)
            elif name == 'text':
                verb, route = 'prompt.answer', dict(question_id=qid)
            else:
                verb, route = 'notification.resolve', dict(notification_id=nid, action_kind='resolved')
            if mode != 'clean':
                c.accept(asset_id=qid)
                c.rpc('notification.resolve', notification_id=nid, action_kind='resolved',
                      selections=['invalid'], error='notification_invalid')
                c.rpc('prompt.answer', question_id=qid, selections=['invalid'], error='prompt_invalid')
            if mode == 'pending':
                c.control('defer')
                c.submit(qid, qid, asset_id=qid)
            before = c.get(asset_id=qid)['review']
            c.rpc(verb, error=None if mode == 'clean' else 'report_unsent_pending', **route, **args)
            assert c.get(asset_id=qid)['review'] == before
            assert (c.state(qid) == 'open') == (mode == 'draft')
            if mode == 'draft':
                c.rpc('notification.resolve', notification_id=nid, action_kind='resolved',
                      custom_text='Skipped by operator')
                assert c.state(qid) != 'open' and c.get(asset_id=qid)['review'] == before
            lines = [p for p in c.control('drain') if f'notification_id={nid}\n' in p]
            expected = ('Skipped by operator' if mode == 'draft' else 'answer=accept' if mode == 'pending'
                        else args.get('text', 'answer=' + name))
            assert len(lines) == 1 and expected in lines[0], lines


def test_a9_client_skip_later_and_clear(c):
    # Phone be9293a7 questionSubmit.ts and daemonQuestionAnswer.ts, web
    # next/questions.js through notification_ipc_bridge and chat_stream_client.
    for qid in ('phone', 'web', 'cancel', 'clear'):
        c.publish(report('pool'), asset_id=qid)
        nid = c.ask(1, qid, qid)
        c.accept(asset_id=qid)
        before = c.get(asset_id=qid)['review']
        if qid in ('phone', 'web'):
            for until in ('2040-01-01T00:00:00.000Z', None):
                c.rpc('prompt.snooze', question_id=qid, until=until)
                status = c.rpc('prompt.status', question_id=qid)['question']
                assert status['state'] == 'open' and bool(status.get('snoozed_until')) == bool(until)
                assert c.get(asset_id=qid)['review'] == before
        if qid == 'phone':
            c.rpc('prompt.answer', question_id=qid, text='Skipped by operator')
        elif qid == 'web':
            c.rpc('notification.resolve', notification_id=nid, action_kind='yes_no',
                  custom_text='Skipped by operator', submit=True, by='operator')
        elif qid == 'cancel':
            c.rpc('prompt.cancel', question_id=qid, note='withdrawn')
        else:
            c.rpc('notification.resolve', notification_id=nid, action_kind='resolved',
                  note='withdrawn', by='operator')
        assert c.state(qid) == ('answered' if qid in ('phone', 'web') else 'dismissed')
        assert c.get(asset_id=qid)['review'] == before


def test_a9_answer_wins(c):
    # Reproduce the two-store crash image from one open card. Both competing
    # commits are made over the wire. Retain the winning notification store
    # together with the review store committed before final delivery.
    c.publish(report('pool'))
    c.ask()
    c.stop()
    backup = c.root / 'initial.db'
    shutil.copyfile(c.root / 'assets.db', backup)
    c.start()
    c.accept()
    c.control('defer')
    c.submit()
    c.stop()
    pending = c.root / 'pending.db'
    (c.root / 'assets.db').replace(pending)
    backup.replace(c.root / 'assets.db')
    c.start()
    c.rpc('prompt.answer', question_id='q1', selections=['reject'], text='older answer')
    assert 'answer=reject' in c.control('drain')[-1]
    c.stop()
    pending.replace(c.root / 'assets.db')
    c.start()
    assert c.author()['accepted'] == ['pool']
    assert not c.control('drain')
    with sqlite3.connect(c.root / 'assets.db') as db:
        assert db.execute('SELECT delivery FROM report_submits').fetchone() == ('superseded',)


def test_a10_anchors(c):
    doc = report('pool', 'hold')
    blocks = doc['sections'][0]['blocks']
    for name in ['same', 'moved', 'gone', 'ambiguous', 'kind', 'removed']:
        blocks.append(dict(type='list', id=name, items=[['one'], ['two']]))
    doc['sections'].append(dict(id='dropped', title='Drop', blocks=[dict(type='para', id='p', runs=['word'])]))
    c.publish(doc)
    c.ask()
    for name in ['same', 'moved', 'gone', 'ambiguous', 'kind', 'removed']:
        c.add(name, block_id=name, part=0)
    c.add('table', block_id='rates', part=1)
    c.add('section', 'dropped', block_id='p')
    c.add('whole', 'intro')
    c.add('fact', block_id='notes', part=0)
    c.add('resolved')
    c.add('keep')
    c.submit()
    c.reply('keep', actor='operator', expected_revision=1)
    for cid in ['resolved', 'keep']:
        c.rpc('asset.comment.resolve', actor=MATE, comment_id=cid)
    c.add('draft')
    c.accept()
    doc['sections'].pop()
    dest = doc['sections'][1]['blocks']
    dest.append(blocks.pop(6))
    for block in blocks:
        if block['id'] == 'moved':
            block['items'].reverse()
        if block['id'] == 'gone':
            block['items'] = [['other']]
        if block['id'] == 'ambiguous':
            block['items'] = [['other'], ['one'], ['one']]
        if block['id'] == 'kind':
            block.clear()
            block.update(id='kind', type='table', columns=['a'], rows=[[['one']]])
    blocks.pop()
    c.publish(doc)
    view = c.get()['review']
    assert view['accepts'] == [] and view['unsent'] == dict(accepts=0, entries=2)
    comments = {r['comment_id']: r for r in view['comments']}
    assert 'resolved' not in comments and comments['keep']['replies'][-1]['sent_revision'] is None
    assert comments['draft']['sent_revision'] is None
    assert comments['same']['section_id'] == 'hold' and comments['same']['part'] == 0
    assert comments['moved']['part'] == 1
    for cid in ('gone', 'ambiguous', 'kind'):
        assert comments[cid]['part'] is None and comments[cid]['block_id'] == cid
        assert comments[cid]['excerpt'] == 'one'
    assert comments['removed']['section_id'] == 'pool' and comments['removed']['block_id'] is None
    assert comments['section']['section_id'] == 'intro' and comments['section']['block_id'] is None
    assert comments['whole']['excerpt'] == 'Capacity'
    assert comments['table']['part'] == 1 and comments['fact']['part'] == 0
    assert c.state() != 'open' and any('[notification.superseded]' in p for p in c.control('drain'))


def test_a11_legacy_upgrade(tmp_path):
    client = Client(tmp_path)
    try:
        # Use only a fresh synthetic session and its generation. Both stores
        # under test come exclusively from the base daemon's checked-in dumps.
        client.start()
        client.stop()
        clone = tmp_path / 'upgraded'
        clone.mkdir(mode=0o700)
        shutil.copyfile(tmp_path / 'sessions.db', clone / 'sessions.db')
        with sqlite3.connect(clone / 'sessions.db') as db:
            generation, = db.execute("SELECT generation FROM v2_session_generations "
                                     "WHERE host='fixture' AND session_name='v2-test'").fetchone()
        source = FIXTURES.parent / 'report_upgrade'
        stored = json.loads((source / 'comments.json').read_text())
        assert len(stored) == 2 and stored[0]['author'] == 'operator'
        added = stored[0]
        with sqlite3.connect(clone / 'assets.db') as db:
            db.executescript((source / 'assets.db.sql').read_text())
            assert not {'part', 'sent_revision'} & {r[1] for r in db.execute('PRAGMA table_info(asset_comments)')}
            assert db.execute('SELECT count(*) FROM asset_comments').fetchone() == (2,)
        with sqlite3.connect(clone / 'notifications.db') as db:
            sql = (source / 'notifications.db.sql').read_text()
            db.executescript(sql.replace('51ebf15f7f244e969cb844697728df76', generation))
        upgraded = Client(clone)
        upgraded.env['TEST_SEED'] = client.env['TEST_SEED']
        client = upgraded
        client.start()
        assert client.rpc('asset.comments.list', spec_id=SPEC)['comments'] == stored
        with sqlite3.connect(clone / 'assets.db') as db:
            assert {'part', 'sent_revision'} <= {r[1] for r in db.execute('PRAGMA table_info(asset_comments)')}
        for qid in ('q1', 'later'):
            question = client.rpc('prompt.status', question_id=qid)['question']
            assert question['state'] == 'open' and question['envelope']['card']['subkind'] == 'report'
            if qid == 'later':
                assert question['snoozed_until'].startswith('2040')
            client.rpc('prompt.answer', question_id=qid, selections=['accept'])
        assert len([p for p in client.control('drain') if 'answer=accept' in p]) == 2
        cid = added['comment_id']
        changed = client.rpc('asset.comment.edit', comment_id=cid, body='edited', spec_id=SPEC)['comment']
        assert changed['author'] == added['author'] and changed['body'] == 'edited'
        client.rpc('asset.comment.delete', comment_id=cid, spec_id=SPEC)
        assert client.rpc('asset.comments.list', spec_id=SPEC)['comments'] == stored[1:]
        sent = client.rpc('asset.comments.send_to_chat', spec_id=SPEC)
        assert sent['unresolved'] == 1 and sent['asset']['review_status'] == 'changes_requested'
        assert any('[asset.review]' in p for p in client.control('drain'))
        assert client.rpc('asset.comment.add', **PHONE, spec_id=SPEC)['comment']['author'] == 'operator'
        client.rpc('asset.comment.add', **PHONE, parent_comment_id='unchecked', spec_id=SPEC)
        client.publish(legacy_doc())
        assert client.rpc('asset.comments.list', spec_id=SPEC)['comments'] == []
        assert 'review' not in client.get()
        client.rpc('asset.review.get', actor=OWNER, error='report_version_1')
        client.accept(error='report_version_1')
        client.submit(error='report_version_1')
        client.reply('missing', error='report_version_1')
        assert 'asset comments' in client.cli('review', 'plan', code=1)
        assert 'report_version_1' in client.cli('comments', 'reply', 'plan', 'c', '--text', 'x', code=1)
    finally:
        client.stop()


def test_a12_commands(c):
    doc = report('pool', 'hold')
    path = c.root / 'report.json'
    path.write_text(json.dumps(doc))
    assert json.loads(c.cli('publish', '--asset-id', 'plan', '--title', 'Capacity', '--type', 'report',
                            '--spec-id', SPEC, '--content-file', str(path)))['type'] == 'asset.publish.ok'
    assert json.loads(json.loads(c.cli('get', 'plan'))['asset']['body']) == doc
    c.ask()
    c.add('c', block_id='rates', part=0)
    c.accept()
    c.submit()
    flags = ['--session', OWNER, '--spec-id', SPEC]
    reply = json.loads(c.cli('comments', 'reply', 'plan', 'c', '--text', 'yes', *flags, '--json', actor=MATE))
    assert reply['comment']['author'] == MATE
    view = c.author()
    assert json.loads(c.cli('review', 'plan', *flags, '--json', actor=MATE)) == view
    assert view['accepted'] == ['pool'] and view['needs_operator'] == ['pool', 'hold']
    assert view['comments'][0]['part'] == 0 and view['comments'][0]['replies'][0]['text'] == 'yes'
    lines = c.cli('review', 'plan')
    assert c.cli('review', 'plan', *flags, actor=MATE) == lines
    for value in ['revision=1', 'schema_version=2', 'accepted=pool', 'needs_operator=pool, hold',
                  'part=0', 'waits_on=operator', 'note c', 'yes', MATE, OWNER]:
        assert value in lines
    assert json.loads(c.cli('comments', 'resolve', 'plan', 'c', *flags, '--json', actor=MATE))['comment']['resolved']
    assert c.author()['comments'] == []
