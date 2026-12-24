"""send-dashboard-link through the real CLI and a real socket: the bound front desk publishes a
catalog board link, with or without a picture, and the daemon refuses boards Web cannot open."""
import asyncio
import hashlib
import json

import pytest

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from notification_answer_fixture import fixture
from main import assemble_server
from store import STREAM_TOKEN_HASH_VERSION
from test_front_desk_digest import _production_dispatcher
from test_send_dashboard_link import BOARDS

PNG = b"\x89PNG\r\n\x1a\n" + b"\x01" * 24
JPEG = b"\xff\xd8\xff\xe0" + b"\x01" * 24


def test_front_desk_publishes_catalog_links_and_refuses_the_rest(tmp_path, monkeypatch, capsys):
    from agent_orch import cli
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
            picture = tmp_path / 'card.png'
            picture.write_bytes(PNG)
            monkeypatch.setattr(cli, 'load_config', lambda: Config(f'ws://127.0.0.1:{port}', '', 'fixture-host', tmp_path))
            monkeypatch.setattr('agent_orch.send_boundary.stream_token_from_env', lambda: 'fd-token')
            monkeypatch.setattr('agent_orch.send_boundary._stream_token_from_file', lambda *a, **k: 'fd-token')
            monkeypatch.setenv('AGENT_ORCH_STREAM_ID', target)
            monkeypatch.setenv('PENTACLE_STREAM_ID', target)
            monkeypatch.delenv('PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID', raising=False)
            parse = cli.build_parser().parse_args
            note = ['--note-type', 'result', '--ref', 'tell:real-tell']

            async def send(*argv):
                args = parse(['send-dashboard-link', *argv, *note])
                code = await asyncio.to_thread(args.func, args)
                cap = capsys.readouterr()
                return code, cap.out, cap.err

            async def links():
                return [(e['text'], e['raw'].get('dashboard_link'), e.get('attachments') or [])
                        for e in await store.fetch_session_event_tail(chat, limit=40) if e['raw'].get('dashboard_link')]
            try:
                code, out, err = await send('fixture-hosted', '--request-id', 'bare')
                assert code == 0, (out, err)
                code, out, err = await send('fixture-adapter', 'a', '--title', 'Item', '--request-id', 'titled')
                assert code == 0, (out, err)
                code, out, err = await send('fixture-assets', 'a', 'b', '--subtitle', 'Shelf', '--image', str(picture),
                                            '--caption', 'With picture', '--request-id', 'pictured')
                assert code == 0, (out, err)
                code, out, err = await send('fixture-hosted', '--request-id', 'bare')
                assert code == 0 and json.loads(out)['duplicate'] is True, (out, err)
                stored = await links()
                assert stored[0] == ('Dashboard: fixture-hosted', {'dashboard': 'fixture-hosted'}, [])
                assert stored[1] == ('Item', {'dashboard': 'fixture-adapter', 'target': {'path': ['a']}, 'title': 'Item'}, [])
                text, link, attachments = stored[2]
                assert (text, link) == ('With picture', {'dashboard': 'fixture-assets', 'target': {'path': ['a', 'b']},
                                                         'subtitle': 'Shelf'})
                assert [a['key'] for a in attachments] == [hashlib.sha256(PNG).hexdigest()]
                assert len(stored) == 3
                for argv in (['fixture-missing'], ['fixture-hidden'], ['fixture-report'], ['fixture-household'],
                             ['fixture-hosted', 'a']):
                    code, out, err = await send(*argv, '--request-id', 'refused-' + argv[0])
                    assert code == 1 and 'dashboard_link_invalid' in err, (argv, out, err)
                assert len(await links()) == 3

                # The wire refusals the command cannot send: each answers dashboard_link_invalid before the
                # desk's own required-field and upload checks, and stores nothing.
                from agent_orch import wsclient
                config = cli.load_config()

                async def upload(data, name):
                    reply = await wsclient.upload_blob_once(config, data, purpose='chat_attachment', filename=name)
                    assert reply.get('type') == 'upload_blob.ok', reply
                    return reply['upload_id']

                async def publish(request, message, ids, link):
                    return await wsclient.assistant_once(config, {
                        'type': 'assistant.publish', 'request_id': request, 'composite_stream_id': chat,
                        'publish_kind': 'prose', 'message': message, 'attachment_ids': ids, 'evidence_refs': [],
                        'dashboard_link': link, 'note_type': 'result', 'ref': 'tell:real-tell'})
                one, two, jpeg = await upload(PNG, 'one.png'), await upload(PNG + b'\x02', 'two.png'), await upload(JPEG, 'three.jpg')
                adapter = {'dashboard': 'fixture-adapter'}
                for name, message, ids in [('empty-text', '', []), ('empty-text-with-picture', ' ', [one]),
                                           ('two-uploads', 'Two', [one, two]), ('jpeg', 'Photo', [jpeg])]:
                    reply = await publish('wire-' + name, message, ids, adapter)
                    assert reply.get('error_code') == 'dashboard_link_invalid', (name, reply)
                design = {'dashboard': 'design', 'target': {'project_id': 'sample-project', 'design_id': 'sample-board'}}
                reply = await publish('wire-design-empty', '', [], design)
                assert reply.get('error_code') == 'assistant_publish_required_fields', ('Design keeps its order', reply)
                assert len(await links()) == 3
            finally:
                await composite.stop()
                await server.close()
    asyncio.run(run())
