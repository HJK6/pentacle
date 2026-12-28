"""The bound front desk cannot publish a dashboard link with a document over a real socket; the link
with its one PNG still publishes."""
import asyncio
import hashlib

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from notification_answer_fixture import fixture
from main import assemble_server
from store import STREAM_TOKEN_HASH_VERSION
from test_front_desk_digest import _production_dispatcher
from test_send_dashboard_link import BOARDS

PNG = b"\x89PNG\r\n\x1a\n" + b"\x01" * 24
PDF = b"%PDF-1.7 fixture dashboard document"


def test_front_desk_refuses_a_link_with_a_document_and_stores_nothing(tmp_path, monkeypatch):
    from agent_orch import cli, wsclient
    from agent_orch.config import Config

    async def run():
        async with fixture(tmp_path, host='fixture-host') as (_, queue, comms, provider, sessions, store):
            target, chat = 'fixture-host:v2-test', 'fixture-host:assistant'
            generation = sessions.get(target)['session_generation']
            await store.update_session('fixture-host', 'v2-test', pane_pid='4242')
            await store.grant_stream_token('fixture-host', 'v2-test', hashlib.sha256(b'fd-token').hexdigest(),
                                           STREAM_TOKEN_HASH_VERSION)

            async def boards():
                return BOARDS
            composite = AssistantComposite(store, config=AssistantCompositeConfig(
                enabled=True, name='assistant', stream_id=chat, direct_primary_stream_id=target,
                direct_primary_generation=generation, strict_publication_default=True),
                dispatch=_production_dispatcher(comms), dashboard_boards=boards)
            server = assemble_server(host='127.0.0.1', port=0, store=store, sessions=sessions,
                                     comms=comms, local_host='fixture-host')
            from main import assemble_blobs
            blobs = assemble_blobs(str(tmp_path / 'blobs'), attachment_store=store)
            await blobs.start()
            comms.blob_store = blobs
            server.blobs = blobs
            server.handlers.update(blobs.wire_handlers())
            server.assistant_composite = composite
            composite.publication_attachments = server._assistant_publication_attachments
            await composite.ensure_projection()
            await sessions.refresh()

            def seed(conn):
                conn.execute("INSERT INTO v2_tell_deliveries(tell_id,reply,created_at) VALUES ('real-tell','{}',0)")
                conn.commit()
            await store.submit(seed)
            port = await server.bind()
            monkeypatch.setattr(cli, 'load_config', lambda: Config(f'ws://127.0.0.1:{port}', '', 'fixture-host', tmp_path))
            monkeypatch.setattr('agent_orch.send_boundary.stream_token_from_env', lambda: 'fd-token')
            monkeypatch.setattr('agent_orch.send_boundary._stream_token_from_file', lambda *a, **k: 'fd-token')
            monkeypatch.setenv('AGENT_ORCH_STREAM_ID', target)
            monkeypatch.setenv('PENTACLE_STREAM_ID', target)
            monkeypatch.delenv('PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID', raising=False)
            config = cli.load_config()

            async def upload(data, name):
                reply = await wsclient.upload_blob_once(config, data, purpose='chat_attachment', filename=name)
                assert reply.get('type') == 'upload_blob.ok', reply
                return reply['upload_id']

            async def publish(request, ids):
                return await wsclient.assistant_once(config, {
                    'type': 'assistant.publish', 'request_id': request, 'composite_stream_id': chat,
                    'publish_kind': 'prose', 'message': 'Shelf', 'attachment_ids': ids, 'evidence_refs': [],
                    'dashboard_link': {'dashboard': 'fixture-assets', 'subtitle': 'Shelf'},
                    'note_type': 'result', 'ref': 'tell:real-tell'})

            async def published():
                return [e for e in await store.fetch_session_event_tail(chat, limit=40) if e['raw'].get('dashboard_link')]

            def publications(conn):
                return conn.execute('SELECT count(*) FROM v2_assistant_composite_publications').fetchone()[0]
            try:
                document, picture = await upload(PDF, 'plan.pdf'), await upload(PNG, 'card.png')
                assert (await store.attachment_upload(document))['media_type'] == 'application/pdf'
                before = await store.submit(publications)
                for name, ids in [('document', [document]), ('picture-and-document', [picture, document])]:
                    reply = await publish('wire-' + name, ids)
                    assert reply.get('error_code') == 'dashboard_link_invalid', (name, reply)
                assert await published() == [] and await store.submit(publications) == before
                # Control: the same link with its one PNG publishes once.
                reply = await publish('wire-picture', [picture])
                assert 'error_code' not in reply, reply
                stored, = await published()
                assert [a['key'] for a in stored['attachments']] == [hashlib.sha256(PNG).hexdigest()]
                assert await store.submit(publications) == before + 1
            finally:
                await composite.stop()
                await server.close()
    asyncio.run(run())
