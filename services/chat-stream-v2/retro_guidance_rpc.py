"""Desk-side verbs for guidance batches and retro proposals.

assistant.guidance.<read|review> and assistant.retro.<open|show|decide|revise|withdraw|dispatch|settle|note|feedback|context>
run the same operations the modules expose, under the authorization assistant.owed uses: the current
desk binding, or an authenticated operator. Reads also admit the ready advisor binding. The daemon
never schedules or registers anything here; the desk calls these.
"""
from __future__ import annotations

import asyncio
import time

import learning_config
import learning_loops
import learning_scheduler
import learning_rpc
import guidance_cursor
import guidance_selector
import retro_proposals

GUIDANCE = ('read', 'review')
RETRO = ('open', 'show', 'decide', 'revise', 'withdraw', 'dispatch', 'settle', 'note', 'feedback', 'context')
VERBS = ('assistant.learning.manage',) + tuple(f'assistant.guidance.{a}' for a in GUIDANCE) + tuple(f'assistant.retro.{a}' for a in RETRO)
WRITES = frozenset({'review', 'open', 'decide', 'revise', 'withdraw', 'dispatch', 'settle', 'note', 'feedback'})
ALLOWED = {
    'guidance.read': {'batch_id', 'part', 'packet'},
    'learning.manage': {'action', 'args'},
    'guidance.review': {'epoch', 'batch_id', 'status', 'covered_parts', 'cost', 'findings', 'context_gaps'},
    'retro.open': {'report_message_id', 'proposals'},
    'retro.show': {'report_id'},
    'retro.decide': {'input_identity', 'decisions'},
    'retro.revise': {'report_id', 'ordinal', 'proposal', 'shown_message_id'},
    'retro.withdraw': {'report_id', 'ordinal'},
    'retro.dispatch': {'report_id'},
    'retro.settle': {'proposal_id', 'version', 'outcome', 'ref', 'attempt'},
    'retro.note': {'report_id', 'message_id', 'ordinal', 'version'},
    'retro.feedback': {'report_id', 'ordinal', 'kind', 'note', 'input_identity'},
    'retro.context': {'report_id', 'input_identity', 'desk_note', 'ordinals'},
}
COMMON = {'type', 'request_id', 'composite_stream_id', '_auth_context', 'stream_token', 'from_stream_id'}


def need(args, *names):
    for name in names:
        if args.get(name) in (None, ''):
            raise ValueError(f'assistant_retro_argument_missing:{name}')


def bound_to(conn, stream, args):
    """The operator input must be a real reply to this report; the desk cannot invent it."""
    bound = retro_proposals.route_reply(conn, stream, args['input_identity'])
    if bound['status'] != 'bound' or bound['report_id'] != args['report_id']:
        raise ValueError('assistant_retro_feedback_unbound')
    return bound


def published_at(conn, stream, message_id):
    """When the named composite publication was made; the showing of a version is dated by it."""
    key = retro_proposals.message_key(message_id)
    row = conn.execute('SELECT created_at FROM v2_assistant_composite_publications WHERE stream_id=? AND publication_key=?',
                       (stream, key[len(retro_proposals.PREFIX):])).fetchone()
    if row is None:
        raise ValueError('assistant_retro_shown_unpublished')
    return row[0]


def own_report(conn, stream, report_id=None, proposal_id=None):
    """A report is reachable only from the conversation that opened it; any other caller sees it as absent."""
    if report_id is None:
        row = conn.execute('SELECT report_id FROM v2_retro_proposal WHERE proposal_id=?', (proposal_id,)).fetchone()
        report_id = row and row[0]
    found = conn.execute('SELECT conversation_id FROM v2_retro_report WHERE report_id=?', (report_id,)).fetchone()
    if found is None or found[0] != stream:
        raise ValueError('retro_report_not_found')


def run(conn, stream, family, action, args, now):
    key = f'{family}.{action}'
    if family == 'retro' and action not in ('open', 'decide', 'settle') and args.get('report_id') not in (None, ''):
        own_report(conn, stream, report_id=args['report_id'])
    if key == 'retro.settle' and args.get('proposal_id') not in (None, ''):
        own_report(conn, stream, proposal_id=args['proposal_id'])
    if key == 'guidance.read':
        need(args, 'batch_id')
        packet = guidance_cursor.load_packet(conn, args['batch_id'])
        part = args.get('part')
        if part is not None and (not isinstance(part, int) or not 1 <= part <= len(packet['parts'])):
            raise ValueError('assistant_guidance_part_invalid')
        out = {'batch_id': packet['batch_id'], 'parts': len(packet['parts']), 'commission': guidance_selector.render_commission(packet, part)}
        from learning_migration import last
        if transition := last(conn):
            out['migration'] = transition
            if transition['phase'] == 'cutover':
                out['commission'] = 'Historical only. Use assistant learning status.'
        if args.get('packet'):
            out['packet'] = packet
        return out
    if key == 'guidance.review':
        need(args, 'batch_id', 'status')
        return guidance_cursor.record_review(conn, args['batch_id'], status=args['status'], covered_parts=args.get('covered_parts') or (),
                                             cost=args.get('cost'), findings=int(args.get('findings') or 0),
                                             context_gaps=int(args.get('context_gaps') or 0), now=now, epoch=args.get('epoch'))
    if key == 'retro.open':
        need(args, 'report_message_id')
        proposals = args.get('proposals') or []
        shown_at = published_at(conn, stream, args['report_message_id']) if proposals else None
        report = retro_proposals.open_report(conn, conversation_id=stream, report_message_id=args['report_message_id'],
                                             proposals=proposals, now=now, shown_at=shown_at)
        return {'report': report}
    if key == 'retro.show':
        need(args, 'report_id')
        return {'report': retro_proposals.snapshot(conn, args['report_id'])}
    if key == 'retro.decide':
        need(args, 'input_identity')
        return retro_proposals.decide(conn, stream=stream, input_identity=args['input_identity'],
                                      decisions=args.get('decisions') or [], now=now)
    if key == 'retro.revise':
        need(args, 'report_id', 'ordinal', 'proposal', 'shown_message_id')
        return retro_proposals.revise(conn, args['report_id'], args['ordinal'], args['proposal'], now,
                                      shown_message_id=args['shown_message_id'],
                                      shown_at=published_at(conn, stream, args['shown_message_id']))
    if key == 'retro.withdraw':
        need(args, 'report_id')
        retro_proposals.withdraw(conn, args['report_id'], now, ordinal=args.get('ordinal'))
        return {'report': retro_proposals.snapshot(conn, args['report_id'])}
    if key == 'retro.dispatch':
        need(args, 'report_id')
        return retro_proposals.claim_approved(conn, args['report_id'], now)
    if key == 'retro.settle':
        need(args, 'proposal_id', 'version', 'outcome', 'attempt')
        result = retro_proposals.settle(conn, args['proposal_id'], args['version'], args['outcome'], args.get('ref'), now,
                                        attempt=args['attempt'])
        return {'settled': {'proposal_id': args['proposal_id'], 'version': args['version'], 'outcome': args['outcome'],
                            'attempt': args['attempt'], 'result': result}}
    if key == 'retro.note':
        need(args, 'report_id', 'message_id')
        retro_proposals.snapshot(conn, args['report_id'])
        ordinal = args.get('ordinal')
        if ordinal is not None and (not isinstance(ordinal, int) or retro_proposals.proposal(conn, args['report_id'], ordinal) is None):
            raise ValueError('retro_proposal_unavailable')
        version = args.get('version')
        if version is not None and not isinstance(version, int):
            raise ValueError('assistant_retro_argument_invalid:version')
        shown_at = published_at(conn, stream, args['message_id']) if version is not None else None
        retro_proposals.note_message(conn, args['report_id'], args['message_id'], ordinal, now, version=version, shown_at=shown_at)
        return {'noted': {'report_id': args['report_id'], 'message_id': retro_proposals.message_key(args['message_id']),
                          'ordinal': ordinal, 'version': version}}
    if key == 'retro.feedback':
        need(args, 'report_id', 'ordinal', 'kind', 'note', 'input_identity')
        if args['kind'] not in retro_proposals.FEEDBACK_KINDS:
            raise ValueError('assistant_retro_feedback_kind_invalid')
        bound_to(conn, stream, args)
        retro_proposals.record_feedback(conn, args['report_id'], args['ordinal'], args['kind'], args['note'], args['input_identity'], now)
        return {'recorded': {'report_id': args['report_id'], 'ordinal': args['ordinal'], 'kind': args['kind']}}
    if key == 'retro.context':
        need(args, 'report_id', 'input_identity')
        bound = bound_to(conn, stream, args)
        ordinals = args.get('ordinals')
        if ordinals is not None and (not isinstance(ordinals, list) or any(not isinstance(o, int) for o in ordinals)):
            raise ValueError('assistant_retro_argument_invalid:ordinals')
        return {'packet': retro_proposals.context_packet(conn, args['report_id'], source_message_id=args['input_identity'],
                                                          feedback=bound['body'], ordinals=ordinals, desk_note=args.get('desk_note'))}
    raise ValueError('assistant_retro_verb_invalid')


class RetroGuidance:
    """The desk verbs' feature object: tables, verbs and the guidance delivery guard, wired by `assemble_server`.

    `write` is the one writer caller; every write the verbs make is submitted through it. Reads run on the
    feature reader and, on a reader error or timeout, return nothing. Until `initialize` has created the
    tables the verbs and the guard fail closed.
    """

    def __init__(self, server):
        self.server = server
        self.store = server.store
        self.ready = False
        self.learning = learning_config.policy()
        self.learning_lock = asyncio.Lock()
        self.inventory_lock = asyncio.Lock()

    async def write(self, fn):
        return await self.store.submit(fn)

    async def read(self, fn):
        return await self.store.read_feature(fn)

    async def initialize(self):
        """Create the feature's tables through its writer. Run in the boot pass before the verbs or the outbound queue are served."""
        def create(conn):
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                guidance_cursor.initialize(conn)
                retro_proposals.initialize(conn)
                learning_loops.initialize(conn, self.learning)
        await self.write(create)
        self.ready = True

    def attach(self, outbound, fleet=None):
        guidance_cursor.attach(outbound, self, fleet)
        learning_scheduler.attach(outbound, self, fleet)

    def wire_handlers(self):
        return {verb: self.handle for verb in VERBS}

    async def handle(self, msg):
        from sessions import VerbError
        server = self.server
        composite = server._composite_for_message(msg)
        if composite is None or (msg.get('composite_stream_id') and not composite.is_stream(msg['composite_stream_id'])):
            raise VerbError('assistant_owed_unauthorized', 'assistant composite unavailable')
        composite.owed.server = server
        try:
            _, family, action = msg['type'].split('.', 2)
            result = await self.request(composite, family, action, msg, msg.get('_auth_context') or {})
            return {'type': msg['type'] + '.ok', **result}
        except ValueError as exc:
            raise VerbError(str(exc).split(':', 1)[0], str(exc)) from exc

    async def request(self, composite, family, action, args, auth):
        """Authorize against the desk binding, then run one operation: a read on the feature reader, a write on the writer."""
        key = f'{family}.{action}'
        if key not in ALLOWED:
            raise ValueError('assistant_retro_verb_invalid')
        extra = set(args) - ALLOWED[key] - COMMON
        if extra:
            raise ValueError('assistant_retro_argument_unknown:' + ','.join(sorted(extra)))
        if not self.ready:
            raise ValueError('assistant_retro_unavailable')
        if key == 'learning.manage':
            return await learning_rpc.request(self, composite, args, auth)
        stream = composite.config.stream_id
        write = action in WRITES

        def op(conn):
            composite.owed.authorize(conn, auth, write)
            return run(conn, stream, family, action, args, time.time())
        if write:
            return await self.write(op)
        try:
            return await self.read(op)
        except ValueError:
            raise
        except Exception as exc:  # a reader error or timeout delivers nothing
            raise ValueError('assistant_retro_unavailable') from exc
