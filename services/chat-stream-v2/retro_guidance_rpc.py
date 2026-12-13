"""Desk-side verbs for guidance batches and retro proposals.

assistant.guidance.<read|review> and assistant.retro.<open|show|decide|revise|withdraw|dispatch|settle>
run the same operations the modules expose, under the authorization assistant.owed uses: the current
desk binding, or an authenticated operator. Reads also admit the ready advisor binding. The daemon
never schedules or registers anything here; the desk calls these.
"""
from __future__ import annotations

import time

import guidance_cursor
import guidance_selector
import retro_proposals

GUIDANCE = ('read', 'review')
RETRO = ('open', 'show', 'decide', 'revise', 'withdraw', 'dispatch', 'settle')
VERBS = tuple(f'assistant.guidance.{a}' for a in GUIDANCE) + tuple(f'assistant.retro.{a}' for a in RETRO)
WRITES = frozenset({'review', 'open', 'decide', 'revise', 'withdraw', 'dispatch', 'settle'})
ALLOWED = {
    'guidance.read': {'batch_id', 'part', 'packet'},
    'guidance.review': {'batch_id', 'status', 'covered_parts', 'cost', 'findings', 'context_gaps'},
    'retro.open': {'report_message_id', 'proposals'},
    'retro.show': {'report_id'},
    'retro.decide': {'input_identity', 'decisions'},
    'retro.revise': {'report_id', 'ordinal', 'proposal'},
    'retro.withdraw': {'report_id', 'ordinal'},
    'retro.dispatch': {'report_id'},
    'retro.settle': {'proposal_id', 'version', 'outcome', 'ref'},
}
COMMON = {'type', 'request_id', 'composite_stream_id', '_auth_context', 'stream_token', 'from_stream_id'}


def need(args, *names):
    for name in names:
        if args.get(name) in (None, ''):
            raise ValueError(f'assistant_retro_argument_missing:{name}')


def run(conn, stream, family, action, args, now):
    key = f'{family}.{action}'
    if key == 'guidance.read':
        need(args, 'batch_id')
        packet = guidance_cursor.load_packet(conn, args['batch_id'])
        part = args.get('part')
        if part is not None and (not isinstance(part, int) or not 1 <= part <= len(packet['parts'])):
            raise ValueError('assistant_guidance_part_invalid')
        out = {'batch_id': packet['batch_id'], 'parts': len(packet['parts']), 'commission': guidance_selector.render_commission(packet, part)}
        if args.get('packet'):
            out['packet'] = packet
        return out
    if key == 'guidance.review':
        need(args, 'batch_id', 'status')
        return guidance_cursor.record_review(conn, args['batch_id'], status=args['status'], covered_parts=args.get('covered_parts') or (),
                                             cost=args.get('cost'), findings=int(args.get('findings') or 0),
                                             context_gaps=int(args.get('context_gaps') or 0), now=now)
    if key == 'retro.open':
        need(args, 'report_message_id')
        report = retro_proposals.open_report(conn, conversation_id=stream, report_message_id=args['report_message_id'],
                                             proposals=args.get('proposals') or [], now=now)
        return {'report': report}
    if key == 'retro.show':
        need(args, 'report_id')
        return {'report': retro_proposals.snapshot(conn, args['report_id'])}
    if key == 'retro.decide':
        need(args, 'input_identity')
        return retro_proposals.decide(conn, stream=stream, input_identity=args['input_identity'],
                                      decisions=args.get('decisions') or [], now=now)
    if key == 'retro.revise':
        need(args, 'report_id', 'ordinal', 'proposal')
        return retro_proposals.revise(conn, args['report_id'], args['ordinal'], args['proposal'], now)
    if key == 'retro.withdraw':
        need(args, 'report_id')
        retro_proposals.withdraw(conn, args['report_id'], now, ordinal=args.get('ordinal'))
        return {'report': retro_proposals.snapshot(conn, args['report_id'])}
    if key == 'retro.dispatch':
        need(args, 'report_id')
        return retro_proposals.claim_approved(conn, args['report_id'], now)
    if key == 'retro.settle':
        need(args, 'proposal_id', 'version', 'outcome')
        retro_proposals.settle(conn, args['proposal_id'], args['version'], args['outcome'], args.get('ref'), now)
        return {'settled': {'proposal_id': args['proposal_id'], 'version': args['version'], 'outcome': args['outcome']}}
    raise ValueError('assistant_retro_verb_invalid')


async def request(composite, family, action, args, auth):
    """Authorize against the desk binding, then run one operation on the store's writer."""
    key = f'{family}.{action}'
    if key not in ALLOWED:
        raise ValueError('assistant_retro_verb_invalid')
    extra = set(args) - ALLOWED[key] - COMMON
    if extra:
        raise ValueError('assistant_retro_argument_unknown:' + ','.join(sorted(extra)))
    stream = composite.config.stream_id

    def op(conn):
        composite.owed.authorize(conn, auth, action in WRITES)
        return run(conn, stream, family, action, args, time.time())
    return await composite.store.submit(op)
