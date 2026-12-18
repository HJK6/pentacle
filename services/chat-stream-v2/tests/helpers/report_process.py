"""Private WebSocket daemon with a synthetic receiving seat. Control via stdin."""
import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import sys

from _shared.operator_auth import OperatorCredentialRegistry
from assets import Assets
from main import assemble_server
from notification_answer_fixture import fixture
from question_guard import QuestionGuard
from store import STREAM_TOKEN_HASH_VERSION
from v2_runtime import iso_now
from voice_answers import insert_binding_conn


async def serve(root):
    log = logging.getLogger('chat_streamd_v2.assets')
    log.setLevel(logging.INFO)
    log.addHandler(logging.FileHandler(root / 'asset.log'))
    reuse = (root / 'sessions.db').exists()
    async with fixture(root, host='fixture', reuse_session=reuse) as env:
        notify, queue, comms, receiver, sessions, store = env
        tokens = {}
        for name in ('v2-test', 'mate', 'other'):
            if not reuse and name != 'v2-test':
                await sessions.open('fixture', name, provider='codex', visibility='visible')
            if name != 'other':
                await store.update_session('fixture', name, spec_id='spec_demo__report',
                                           spec_ids='["spec_demo__report"]')
            token = hashlib.sha256((os.environ["TEST_SEED"] + name).encode()).hexdigest()
            tokens['fixture:' + name] = token
            await store.grant_stream_token('fixture', name, hashlib.sha256(token.encode()).hexdigest(),
                                           STREAM_TOKEN_HASH_VERSION)
        await sessions.refresh()
        server = assemble_server(host='127.0.0.1', port=0, store=store, sessions=sessions,
                                 comms=comms, local_host='fixture')
        server.operator_credential_registry = OperatorCredentialRegistry(root / 'operator.json')
        credential = server.operator_credential_registry.issue('pentacle')[1]
        assets = Assets(str(root / 'assets.db'), sessions=sessions, comms=comms, broadcast=server.broadcast)
        notify.report_assets = assets
        assets.notify = server.notify = notify
        notify.question_guard = QuestionGuard(store=store, notify=notify)
        server.handlers.update(assets.wire_handlers())
        server.handlers.update(notify.wire_handlers())
        await assets.start()
        try:
            if (root / 'fail-final').exists():
                async def reject_delivery(receipt):
                    assert not receipt['result']['left']
                    if (root / 'fail-final').read_text() == 'transient':
                        raise TimeoutError()
                    raise RuntimeError("permanent delivery error")
                notify.deliver_report_submit = reject_delivery
            if hasattr(assets, 'recover_submits'):
                await assets.recover_submits()
            port = await server.bind()
            print(json.dumps(dict(port=port, credential=credential, tokens=tokens)), flush=True)
            while line := await asyncio.to_thread(sys.stdin.readline):
                command = line.strip()
                if command == 'stop':
                    break
                if command == 'drain':
                    await queue.drain_once(force=True)
                    result = receiver.pastes[:]
                elif command.startswith('voice '):
                    _, qid, nid = command.split()
                    actor = 'fixture:mate'

                    async def binding():
                        return dict(stream_id=actor, generation=sessions.get(actor)['session_generation'])
                    notify._assistant_binding = binding
                    notify._assistant_stream_id = 'fixture:assistant'
                    item = dict(key=qid, question_id=qid, notification_id=nid,
                                producer_stream_id='fixture:v2-test', surface_stream_id='fixture:v2-test')
                    prepared = dict(recording_id=qid, status=dict(state='bound', stale_keys=[]),
                                    binding=dict(items=[item]))
                    await store.submit(lambda conn: insert_binding_conn(
                        conn, stream_id='fixture:assistant', input_identity=qid,
                        actor_stream_id='operator:test', prepared=prepared, created_at=iso_now()))
                    result = True
                elif command == 'defer':
                    # Suppress just the first delivery attempt to exercise recovery
                    # from a concurrent older answer, publication or review write.
                    original = assets._deliver_submit

                    async def defer(record):
                        assets._deliver_submit = original
                    assets._deliver_submit = defer
                    result = True
                elif command == 'crash':
                    # Stop *after* the real store transaction, before either delivery.
                    async def interrupt(record):
                        os._exit(73)
                    assets._deliver_submit = interrupt
                    result = True
                else:
                    raise ValueError(command)
                print(json.dumps(result), flush=True)
        finally:
            await server.close()
            await assets.stop()


asyncio.run(serve(Path(sys.argv[1])))
