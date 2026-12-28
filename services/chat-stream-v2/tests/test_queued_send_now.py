"""Queued control uses the durable Store and ordinary Comms delivery."""
import asyncio
import hashlib
import json
from datetime import datetime, timezone
import shutil
import tempfile
from unittest.mock import patch

import pytest
from claude_jsonl_norm import normalize_claude_jsonl_record
from queued_send_now import QueuedSendNow, PINS, claude_queue_composer_empty
from sessions import VerbError
from test_codex_capacity_retry import Harness, SID

GEN = 'test-generation'
RETIRED_CODEX_PIN = {
    'version': 'codex-cli 0.160.0',
    'executable_sha256': '112fae7a5a1223e673c8a1791d32338f37df8b527ff1159bb8adac6c4dbf1b4b',
    'executable': '/fixture-only',
}

async def qualified_source(_row):
    return {'pane_identity': ['8123', 'fixture-start']}

AUTH = {'operator_authenticated': True, 'operator_principal': 'operator:fixture'}


def test_real_operator_send_now_retains_cap_exemption_through_native_control():
    provider = 'claude'
    async def run():
        from dataclasses import replace
        from account_runtime import AccountRuntime
        from test_account_rotation import binding,observation
        account=replace(binding(host='fixture',provider=provider),version=PINS[provider][0],
                        executable_sha256=PINS[provider][1],executable='/fixture-only')
        h=await setup(provider=provider,account=account.public())
        runtime=AccountRuntime(h.store,h.sessions,policy={'enabled':True})
        runtime.comms=h.comms;h.comms.account_runtime=runtime
        try:
            await runtime.run(lambda a:a.register(account))
            now=runtime.clock();obs=observation(account);obs['observed_at']=now
            obs['windows']['weekly'].update(pct=100,reset_at=now+1000)
            await runtime.record_observation(account,obs)
            from test_account_pool_control import control
            def seed(a):
                a.conn.execute('INSERT INTO kv VALUES (?,?)',(f'account.pool-control:{provider}:{account.pool_id}',json.dumps(control())))
                a.conn.commit()
            await runtime.run(seed)
            auth=dict(AUTH,credential_id='fixture')
            with patch('queued_send_now.claude_composer_empty',return_value=True):
                await h.controller.send(message(_auth_context=auth))
            assert h.tmux.keys
        finally: await finish(h)
    asyncio.run(run())


async def setup(path=None, provider='claude', account=None):
    # The runnable scan uses the feature reader, which needs a file-backed Store.
    tmpdir = tempfile.mkdtemp(prefix='queued-send-now-') if path is None else None
    h = Harness(path or tmpdir + '/sessions.db')
    h.tmpdir = tmpdir
    await h.store.open_session('fixture', 'v2-capacity', provider=provider,
        pane_pid='8123', pane_status='pane_alive', bootstrap_state='ready',
        observer_binding={'generation': GEN, 'pane_pid': '8123'}, session_generation=GEN,
        account_binding=account or {'version': PINS[provider][0], 'executable_sha256': PINS[provider][1], 'executable': '/fixture-only'})
    await h.open(reopen=True)
    h.controller = QueuedSendNow(h.store, h.sessions, h.comms, h.tmux,
        source_snapshot=qualified_source, owner='owner-1', verify_executable=lambda row: asyncio.sleep(0, result=True))
    h.comms.queued_send_now = h.controller
    # Deterministically exercise reconciliation, independent of background scheduling.
    h.controller.request_tick = lambda: None
    h.tmux.screen = ('OpenAI Codex\n• Messages to be submitted after next tool call\n  selected input\n› \n  gpt-6-test high'
        if provider == 'codex' else 'Claude Code\n❯ selected input\n  ctrl+x ctrl+s to send now\n\n❯ \n')
    await h.store.append_send_receipt(to_stream_id=SID, request_id='selected', receipt_id='receipt',
        state='accepted', wire_text='selected input', display_text='selected input', attachments=[],
        delivery='landed', submission_confirmed=False, optimistic_id='optimistic', reason='provider_queued',
        actor_stream_id='operator:fixture', actor_trusted=True)
    await h.controller.bind_receipt_locked(SID, GEN, 'selected', 'receipt')
    return h


def message(**changes):
    return {'host': 'fixture', 'session_name': 'v2-capacity', 'request_id': 'control-1',
        'expected_session_generation': GEN,
        'queued_send_now': {'original_request_id': 'selected', 'optimistic_id': 'optimistic'},
        '_auth_context': AUTH, **changes}


async def intake(h):
    h.index += 1
    event = normalize_claude_jsonl_record({
        'type': 'user',
        'uuid': f'fixture-intake-{h.index}',
        'timestamp': datetime.fromtimestamp(h.now, timezone.utc).isoformat(),
        'message': {'role': 'user', 'content': 'selected input'},
    }, host='fixture', session_name='v2-capacity')[0]
    event['request_id'] = 'selected'
    await h.append(event)


async def finish(h):
    await h.controller.close()
    h.close()
    if getattr(h, 'tmpdir', None):
        shutil.rmtree(h.tmpdir, ignore_errors=True)


def test_once_only_keys_repeated_click_and_no_original_repaste():
    async def run():
        h = await setup()
        try:
            with patch('queued_send_now.claude_composer_empty', return_value=True):
                first = await h.controller.send(message())
                for n in range(5):
                    h.now += 61
                    result = await h.controller.send(message(request_id='retry-'+str(n)))
                    assert result['coalesced']
                    assert 'interrupted' not in result
            assert h.tmux.keys == [('send-keys', '-t', '=v2-capacity:', 'C-x', 'C-s')]
            assert h.tmux.pastes == []
            assert first['landed'] is False
            assert 'interrupted' not in first
        finally:
            await finish(h)
    asyncio.run(run())


def test_claude_lost_shortcut_ack_retries_without_a_second_key():
    async def run():
        h = await setup()
        try:
            original_run = h.tmux.run

            async def lost_ack(*args, **kwargs):
                await original_run(*args, **kwargs)
                raise RuntimeError('synthetic lost acknowledgement')

            h.tmux.run = lost_ack
            with patch('queued_send_now.claude_composer_empty', return_value=True):
                with pytest.raises(RuntimeError, match='lost acknowledgement'):
                    await h.controller.send(message())
            assert h.tmux.keys == [('send-keys', '-t', '=v2-capacity:', 'C-x', 'C-s')]
            assert h.tmux.pastes == []

            await h.controller.close()
            h.tmux.run = original_run
            h.controller = QueuedSendNow(h.store, h.sessions, h.comms, h.tmux,
                source_snapshot=qualified_source, owner='after-crash',
                verify_executable=lambda row: asyncio.sleep(0, result=True))
            h.controller.request_tick = lambda: None
            h.comms.queued_send_now = h.controller
            with patch('queued_send_now.claude_composer_empty', return_value=True):
                reply = await h.controller.send(message(request_id='retry'))
            assert len(h.tmux.keys) == 1 and h.tmux.pastes == []
            assert reply.get('error_code') == 'queued_send_now_indeterminate'
            await h.controller.tick()
            key = h.controller.operation_key(SID, GEN, 'selected')
            operation, _ = await h.controller._record(key)
            assert operation['state'] == 'indeterminate'
            assert len(h.tmux.keys) == 1 and h.tmux.pastes == []

            await intake(h)
            await h.controller.tick()
            operation, _ = await h.controller._record(key)
            assert operation['state'] == 'completed'
            assert operation['reason'] == 'native_intake_observed'
            reply = await h.controller.send(message(request_id='after-intake'))
            assert reply['coalesced']
            assert len(h.tmux.keys) == 1 and h.tmux.pastes == []
        finally:
            await finish(h)
    asyncio.run(run())


def test_already_consumed_receipt_never_interrupts_even_if_ui_proof_delayed():
    async def run():
        h = await setup()
        try:
            await intake(h)
            reply = await h.controller.send(message())
            assert reply['coalesced'] and h.tmux.keys == [] and h.tmux.pastes == []
        finally:
            await finish(h)
    asyncio.run(run())


@pytest.mark.parametrize('invalid', ['actor', 'generation', 'identity', 'unqualified', 'no-queue'])
def test_denial_and_uncertain_native_ownership_never_dispatch(invalid):
    async def run():
        h = await setup()
        try:
            msg = message()
            if invalid == 'actor': msg['_auth_context'] = {**AUTH, 'operator_principal': 'operator:other'}
            if invalid == 'generation': msg['expected_session_generation'] = 'old'
            if invalid == 'identity': msg['queued_send_now'] = {'original_request_id': 'selected', 'optimistic_id': 'other'}
            if invalid == 'unqualified': h.controller.verify_executable = lambda row: asyncio.sleep(0, result=False)
            if invalid == 'no-queue': h.tmux.screen = 'Claude Code\n❯ \n'
            with pytest.raises(VerbError): await h.controller.send(msg)
            assert h.tmux.keys == [] and h.tmux.pastes == []
        finally:
            await finish(h)
    asyncio.run(run())


def test_receipt_from_previous_generation_cannot_control_reused_same_second_name():
    async def run():
        h = await setup()
        try:
            old = await h.store.fetch_session('fixture', 'v2-capacity')
            await h.store.open_session('fixture', 'v2-capacity', provider='claude',
                pane_pid='8123', pane_status='pane_alive', bootstrap_state='ready',
                session_generation='replacement', created_at=old['created_at'], account_binding=old['account_binding'])
            await h.sessions.refresh()
            # Matching text/chrome and a fresh generation supplied by a stale
            # caller cannot transfer an old receipt to the replacement pane.
            with pytest.raises(VerbError):
                await h.controller.send(message(expected_session_generation='replacement'))
            assert h.tmux.keys == []
        finally:
            await finish(h)
    asyncio.run(run())


def test_native_dim_queue_placeholder_is_not_typed_identical_text():
    hint = 'Press up to edit queued messages'
    suffix = '\n─────────\npaste again to expand\n'
    styled = '❯\xa0\x1b[2m\x1b[39m' + hint + '\x1b[0m' + suffix
    assert claude_queue_composer_empty(styled)
    assert claude_queue_composer_empty(styled.replace('paste again to expand', 'paste again to expand   Ctrl+Y to paste deleted text'))
    assert not claude_queue_composer_empty('❯ ' + hint + suffix)
    assert not claude_queue_composer_empty('❯ \x1b[38;5;2m' + hint + suffix)
    assert not claude_queue_composer_empty('❯ unrelated draft' + suffix)
    assert not claude_queue_composer_empty('❯\nrelated multiline draft' + suffix)
    assert not claude_queue_composer_empty('❯\nunknown native footer')


def test_native_intake_ahead_of_ingest_never_dispatches_a_late_shortcut():
    async def run():
        h = await setup()
        try:
            async def ahead(row):
                source = await qualified_source(row)
                source['input_candidates'] = [{'wire_digest': hashlib.sha256(b'selected input').hexdigest(), 'timestamp': '9999-01-01T00:00:00Z'}]
                return source
            h.controller.source_snapshot = ahead
            with pytest.raises(VerbError): await h.controller.send(message())
            assert h.tmux.keys == []
        finally:
            await finish(h)
    asyncio.run(run())


def test_codex_generation_close_cannot_enter_during_queued_input():
    async def run():
        h = await setup(provider='codex', account=RETIRED_CODEX_PIN)
        h.stamp_send_echo = True
        at_paste, release_paste, close_attempted, close_entered = (asyncio.Event() for _ in range(4))
        send_task = close_task = None
        try:
            h.tmux.screen = 'OpenAI Codex\n• Messages to be submitted after next tool call\n  new queued operator\n› \n  gpt-6-test high'
            paste = h.tmux.paste
            async def blocked_paste(name, text):
                at_paste.set()
                await release_paste.wait()
                return await paste(name, text)
            h.tmux.paste = blocked_paste
            send_task = asyncio.create_task(h.comms.send({'host': 'fixture', 'session_name': 'v2-capacity',
                'text': 'new queued operator', 'request_id': 'binding-send', '_auth_context': AUTH}))
            await asyncio.wait_for(at_paste.wait(), 2)
            async def close_generation():
                close_attempted.set()
                async with h.sessions._lifecycle_lock('fixture', 'v2-capacity'):
                    close_entered.set()
                    await h.store.update_session('fixture', 'v2-capacity', status='closed')
            close_task = asyncio.create_task(close_generation())
            await close_attempted.wait()
            await asyncio.sleep(0)
            assert not close_entered.is_set(), 'generation closed between validation/binding and native input'
            release_paste.set()
            await asyncio.wait_for(send_task, 2)
            await asyncio.wait_for(close_task, 2)
            assert close_entered.is_set()
        finally:
            release_paste.set()
            await asyncio.gather(*(t for t in [send_task, close_task] if t is not None), return_exceptions=True)
            await finish(h)
    asyncio.run(run())


def test_retired_codex_control_leaves_ordinary_queued_delivery_intact(tmp_path):
    async def run():
        h = await setup(str(tmp_path / 'sessions.db'), provider='codex', account=RETIRED_CODEX_PIN)
        h.stamp_send_echo = True
        try:
            key = h.controller.operation_key(SID, GEN, 'selected')
            finished_key = h.controller.operation_key(SID, GEN, 'finished')
            finished = {'state': 'completed', 'route': 'codex-continue', 'reason': 'confirmed'}
            await h.controller._record(finished_key, create=finished)
            before = await h.store.get_send_receipt(SID, 'selected')
            with pytest.raises(VerbError) as rejected:
                await h.controller.send(message())
            assert rejected.value.code == 'queued_send_now_unsupported'
            await h.controller.tick()
            operation, _ = await h.controller._record(key)
            assert operation['state'] == 'cancelled'
            assert (await h.controller._record(finished_key))[0] == finished
            assert await h.store.get_send_receipt(SID, 'selected') == before

            body = 'ordinary queued input'
            h.tmux.screen = 'OpenAI Codex\n› \n  gpt-6-test high'
            paste = h.tmux.paste

            async def joins_the_queue(*args, **options):
                pasted = await paste(*args, **options)
                h.tmux.screen = ('OpenAI Codex\n• Messages to be submitted after next tool call\n'
                                 f'  ↳ {body}\n› \n  gpt-6-test high')
                return pasted
            h.tmux.paste = joins_the_queue
            result = await h.comms.send({
                'host': 'fixture', 'session_name': 'v2-capacity',
                'text': body, 'request_id': 'ordinary-codex-send', '_auth_context': AUTH,
            })
            assert result['delivery'] == 'landed' and result['provider_queued']
            assert h.tmux.pastes == [body]
            assert h.tmux.keys == []
            new_key = h.controller.operation_key(SID, GEN, 'ordinary-codex-send')
            assert (await h.controller._record(new_key))[0] is None
        finally:
            await finish(h)

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["timeout", "oserror"])
def test_local_claude_source_failure_never_dispatches(fault, monkeypatch):
    from ingest import Ingest

    async def run():
        h = await setup()
        try:
            async def no_current_root(*_args):
                if fault == "oserror":
                    raise OSError("unavailable pane identity")
                await asyncio.sleep(4.25)
                return (8123, "fixture-start")

            monkeypatch.setattr(Ingest, "_provider_root", no_current_root)
            h.controller.source_snapshot = h.controller._source_snapshot
            with pytest.raises(VerbError) as refused:
                await asyncio.wait_for(h.controller.send(message()), timeout=6)
            assert refused.value.code == "queued_send_now_source_unproven"
            key = h.controller.operation_key(SID, GEN, "selected")
            saved, _ = await h.controller._record(key)
            assert saved["state"] == "queued"
            assert h.tmux.keys == h.tmux.pastes == []
            assert not h.sessions._lifecycle_lock("fixture", "v2-capacity").locked()
            assert not h.comms._pane_input_lock(SID).locked()
        finally:
            await finish(h)

    asyncio.run(run())


def test_missing_registration_cannot_downgrade_a_stamped_send_to_ordinary():
    async def run():
        h = await setup()
        try:
            # Model a lost registration. The durable queued claim still names it.
            def stamp(conn):
                with conn:
                    assert conn.execute("""UPDATE v2_send_receipts SET meta_json=json_set(
                        coalesce(meta_json,'{}'), '$._registered_chat', json_object('thread_id','missing'))
                        WHERE to_stream_id=? AND request_id='selected'""", (SID,)).rowcount == 1
            await h.store.submit(stamp)
            with patch('queued_send_now.claude_composer_empty', return_value=True), pytest.raises(VerbError) as exc:
                await h.controller.send(message())
            assert exc.value.code == "thread_chat_stale"
            assert not h.tmux.keys and not h.tmux.pastes
        finally:
            await finish(h)
    asyncio.run(run())


@pytest.mark.parametrize("intake_before_retry", [False, True])
def test_denial_at_key_guard_allows_rechecked_retry(intake_before_retry):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def registered(*args, **kwargs):
        yield {"registration": "thread-chat-fixture"}

    async def run():
        h = await setup()
        try:
            key = h.controller.operation_key(SID, GEN, "selected")
            denied = VerbError("thread_chat_unauthorized", "Unavailable", phase="not_started")
            with (patch("thread_chat.input_guard", registered),
                  patch("thread_chat.check_operator", side_effect=[denied, None]) as check,
                  patch("queued_send_now.claude_composer_empty", return_value=True)):
                with pytest.raises(VerbError) as exc:
                    await h.controller.send(message())
                assert exc.value is denied
                assert not h.tmux.keys and not h.tmux.pastes
                operation, _ = await h.controller._record(key)
                assert operation["state"] == "queued" and operation["receipt_id"] == "receipt"
                if intake_before_retry:
                    await intake(h)
                await h.controller.send(message(request_id="retry"))
                await h.controller.send(message(request_id="again"))
                assert check.call_count == (1 if intake_before_retry else 2)
                assert len(h.tmux.keys) == (0 if intake_before_retry else 1)
                assert not h.tmux.pastes
        finally:
            await finish(h)
    asyncio.run(run())
