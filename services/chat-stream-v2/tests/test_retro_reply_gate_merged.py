"""The explicit reply gate admits a reminder nudge and a retro report, and still refuses any other proactive note."""
import pytest
from types import SimpleNamespace

import retro_proposals as rp
from retro_guidance_rpc import RetroGuidance
from test_assistant_owed import run, auth, note, ROOT, ASSISTANT
from test_owed_followup import Clock, setup, remind, run_days, nudges, CHI

ITEM = dict(problem='p', change='exact change', benefit='b', downside='d', test='t', evidence=['e'])


async def reply(h, identity, reply_to):
    return await h.composite.accept_input({'message': 'ok', 'msg_id': identity, 'request_id': identity, 'reply_to_message_id': reply_to},
                                          operator_principal='operator:fixture')


def test_a_nudge_and_a_retro_report_are_admitted_and_any_other_proactive_note_is_refused(tmp_path):
    async def body(h):
        await RetroGuidance(SimpleNamespace(store=h.store)).initialize()
        clock = Clock(); clock.at('2027-01-04T12:00:00Z'); setup(h, clock)
        await remind(h, local_time='09:00', tz=CHI, extra='unlimited')
        await run_days(h, clock, 1)
        nudge = 'publication:' + (await nudges(h))[0]['publication_key']
        await h.route('op-0')
        for key in ('retro-report-1', 'plain-note-1'):
            await h.composite.publish(note(h, key, ref='message:op-0'), actor_stream_id=ROOT)
        opened = await h.store.submit(lambda c: rp.open_report(c, conversation_id=ASSISTANT, report_message_id='publication:retro-report-1',
                                                               proposals=[ITEM], now=clock()))
        assert opened['report_id']
        await reply(h, 'reply-nudge', nudge)
        await reply(h, 'reply-report', 'publication:retro-report-1')
        assert (await h.store.submit(lambda c: rp.route_reply(c, ASSISTANT, 'reply-report')))['status'] == 'bound'
        # The nudge is not a retro report, and the report is not a reminder.
        assert (await h.store.submit(lambda c: rp.route_reply(c, ASSISTANT, 'reply-nudge')))['status'] == 'unrelated'
        with pytest.raises(ValueError, match='assistant_explicit_reply_unresolved'):
            await reply(h, 'reply-plain', 'publication:plain-note-1')
        with pytest.raises(ValueError, match='assistant_explicit_reply_unresolved'):
            await reply(h, 'reply-unknown', 'publication:never-published')
    run(tmp_path, body)
