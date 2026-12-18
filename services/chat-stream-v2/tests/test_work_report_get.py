"""Accepted report lookup and the publisher's read-only credential."""
import asyncio
import json
import os
from pathlib import Path
import sys

import pytest

from ledger import Ledger
from server import Server
from main import assemble_server
from store import Store
from test_report_disposition_context import setup, payload
from test_system_notification_producer import Peer


def test_report_reader_lookup_and_scope(tmp_path, monkeypatch):
    token = tmp_path / "reader-token"
    token.write_text("synthetic-reader-secret")
    token.chmod(0o600)
    monkeypatch.setenv("PENTACLE_WORK_REPORT_READER_TOKEN_FILE", str(token))

    async def run():
        store = Store(":memory:")
        store.start()
        server = assemble_server(store=store)
        peer = Peer("127.0.0.1")

        async def rpc(kind, **extra):
            return (await server._dispatch(json.dumps({"type": kind, "request_id": "lookup", **extra}),
                                           websocket=peer))[0]

        try:
            hello = await rpc("hello", from_stream_id="work-report-reader", stream_token="synthetic-reader-secret",
                              subscribe={"snapshot": False, "mode": "rpc"})
            assert hello["type"] == "ready", hello
            assert server._client_system_producers[peer] == "work-report-reader"
            assert not server._operator_authenticated(peer)
            missing = await rpc("work.report.get", report_id="missing")
            assert missing["error_code"] == "not_found", missing
            absent = await rpc("work.lane.state", lane_id="wl-missing")
            assert set(absent) == {"type", "request_id", "lane_id", "state", "parked", "version", "observed_at"}
            assert absent["state"] == "absent" and absent["version"] == 0
            assert (await rpc("work.lane.state", lane_id="wl-missing", members=True))["error_code"] == "invalid_lane_lookup"
            from sessions import VerbError
            with pytest.raises(VerbError, match="publisher reader"):
                await server._on_work_lane_state({"lane_id": "wl-missing", "_auth_context": {"operator_authenticated": True}})
            for verb in ("work_lanes.list", "work_lane.set_state", "list_sessions", "session_close", "send", "notification.create", "report", "work.owed", "unknown.verb"):
                assert (await rpc(verb))["error_code"] == "system_producer_forbidden"
            token.unlink()
            assert (await rpc("work.report.get", report_id="missing"))["error_code"] == "system_producer_auth_required"
        finally:
            store.stop()

    asyncio.run(run())


def test_real_socket_cli_accepted_and_rejected_reports(tmp_path, monkeypatch):
    token = tmp_path / "reader-token"
    token.write_text("synthetic-reader-secret")
    token.chmod(0o600)
    monkeypatch.setenv("PENTACLE_WORK_REPORT_READER_TOKEN_FILE", str(token))

    async def run():
        store = Store(":memory:")
        store.start()
        server = None
        try:
            sessions = await setup(store)
            await store.update_session("host-a", "reporter", spec_ids=["spec_demo__item_00"], spec_binding_provenance=[{
                "spec_id": "spec_demo__item_00", "provenance": "spawn_explicit",
                "granting_principal": "operator", "granted_at": "2026-10-22T19:00:00Z"}])
            await sessions.refresh()
            snapshot = await Ledger(store, sessions=sessions)._report_routing_snapshot("host-a:reporter")
            reporter = await store.fetch_session("host-a", "reporter")
            await store.record_report_rejection("host-a:reporter", session_generation=reporter["session_generation"],
                                                status="done", reason="synthetic rejected attempt")
            saved = await store.put_report(payload("accepted-after-rejection"), routing_snapshot=snapshot)
            await sessions.close("host-a", "reporter", close_kind="operator_close")
            server = assemble_server(store=store, sessions=sessions, port=0)
            port = await server.bind()
            env = {"PATH": os.environ["PATH"], "LANG": "C.UTF-8",
                   "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "agent-orch"),
                   "AGENT_ORCH_WS_URL": f"ws://127.0.0.1:{port}", "AGENT_ORCH_HOST_ID": "fixture",
                   "AGENT_ORCH_TOKEN": "synthetic-operator-must-not-leak",
                   "AGENT_ORCH_STREAM_ID": "arbitrary:seat", "AGENT_ORCH_STREAM_TOKEN": "wrong-seat-secret",
                   "PENTACLE_WORK_REPORT_READER_TOKEN": "synthetic-reader-secret",
                   "AGENT_ORCH_RUNTIME_DIR": str(tmp_path / "cli")}

            async def cli(report_id, command=("report", "get")):
                proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_orch.cli", *command,
                    report_id, "--json", "--timeout", "3", env=env,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                out, err = await asyncio.wait_for(proc.communicate(), 8)
                assert not err, err.decode()
                return proc.returncode, json.loads(out)

            code, response = await cli(saved["report_id"])
            # A1.4: a named reader credential plus seat identity is ambiguous.
            assert code == 1 and response["error_code"] == "unavailable"
            # The installed publisher and reader launcher strip seat identity.
            env.pop("AGENT_ORCH_STREAM_ID")
            env.pop("AGENT_ORCH_STREAM_TOKEN")
            code, response = await cli(saved["report_id"])
            assert code == 0, response
            expected = {key: saved[key] for key in (
                "report_id", "status", "from_stream_id", "provenance_qualified_spec_ids", "created_at")}
            assert {k: v for k, v in response.items() if k not in {"type", "request_id"}} == expected
            assert response["provenance_qualified_spec_ids"] == ["spec_demo__item_00"]
            from contextlib import asynccontextmanager
            from types import SimpleNamespace

            @asynccontextmanager
            async def evidence(spec):
                yield {}

            server.notify = SimpleNamespace(wait_question_input=evidence)
            check = {"spec_id": "spec_demo__item_00", "source": "waiting", "previous": "2027-01-01T00:00:00Z",
                     "revisions": {"spec.md": "a"*64, "summary.md": "b"*64}, "next_action": "Compare samples.",
                     "wait_set_at": "2027-01-02T00:00:00Z", "wait_until": "2027-01-03T00:00:00Z",
                     "wait_reason": "Collect more data."}
            code, response = await cli(json.dumps(check), ("work", "wait-check"))
            assert code == 0 and response["check"] == check and response["allowed"] is False, response
            code, response = await cli("rejected-only-not-ingested")
            assert code == 1 and response["error_code"] == "not_found"
            env["PENTACLE_WORK_REPORT_READER_TOKEN"] = "bad-reader-secret"
            code, response = await cli(saved["report_id"])
            assert code == 1 and response["error_code"] == "unavailable"
        finally:
            if server:
                await server.close()
            store.stop()

    asyncio.run(run())


@pytest.mark.parametrize("bad_token", [False, True])
def test_reader_refuses_snapshot_spoof_and_unsafe_token_permissions(tmp_path, monkeypatch, bad_token):
    token = tmp_path / "reader-token"
    token.write_text("synthetic-reader-secret")
    token.chmod(0o644 if bad_token else 0o600)
    monkeypatch.setenv("PENTACLE_WORK_REPORT_READER_TOKEN_FILE", str(token))

    async def run():
        server = assemble_server()
        for claim, subscribe in (("work-report-reader", {"snapshot": True}),
                                 ("arbitrary:seat", {"snapshot": False, "mode": "rpc"}),
                                 ("work-report-reader", {"snapshot": False, "mode": "rpc"})):
            if bad_token and claim != "work-report-reader":
                continue  # An unreadable file cannot identify another token claim.
            peer = Peer("127.0.0.1")
            frames = await server._dispatch(json.dumps({"type": "hello", "from_stream_id": claim,
                "stream_token": "synthetic-reader-secret", "subscribe": subscribe}), websocket=peer)
            if bad_token or claim != "work-report-reader" or subscribe.get("snapshot"):
                assert frames[0]["error_code"] == "system_producer_auth_required"
            else:
                assert [f["type"] for f in frames] == ["ready"]
    asyncio.run(run())


def test_unavailable_lookup_is_typed_and_bounded(tmp_path, monkeypatch):
    from agent_orch.config import Config
    from agent_orch.work_report_cli import get_report

    monkeypatch.setenv("PENTACLE_WORK_REPORT_READER_TOKEN", "synthetic-reader-secret")
    config = Config("ws://127.0.0.1:1", "", "fixture", tmp_path)
    response = asyncio.run(get_report(config, "anything", timeout=0.05))
    assert response["error_code"] == "unavailable"


def test_typed_qa_evidence_is_service_only_and_minimized(tmp_path, monkeypatch):
    """The installed reader gets immutable review evidence, never opaque report payload."""
    token = tmp_path / 'reader-token'
    token.write_text('synthetic-reader-secret')
    token.chmod(0o600)
    monkeypatch.setenv('PENTACLE_WORK_REPORT_READER_TOKEN_FILE', str(token))

    async def run():
        store = Store(':memory:'); store.start()
        server = None
        try:
            sessions = await setup(store)
            await store.update_session('host-a', 'reporter', spec_ids=['spec_demo__item_00'], spec_binding_provenance=[{
                'spec_id': 'spec_demo__item_00', 'provenance': 'spawn_explicit',
                'granting_principal': 'operator', 'granted_at': '2026-10-22T19:00:00Z'}])
            await sessions.refresh()
            snapshot = await Ledger(store, sessions=sessions)._report_routing_snapshot('host-a:reporter')
            review = {'candidate_identity': 'a' * 40, 'reviewed_scope': '{"exact":"manifest"}',
                      'gate_evidence_digest': 'b' * 64, 'commission_msg_id': 0,
                      'opaque_private_field': 'must-not-return'}
            saved = await store.put_report(payload('qa-evidence', qa_verdict='accept', target_sha='a' * 40,
                extras={'qa_review': review, 'private_extra': 'must-not-return'},
                details={'private_body': 'must-not-return'}), routing_snapshot=snapshot)
            await store.submit(lambda conn: conn.execute(
                "INSERT INTO v2_qa_commissions (reviewer,generation,msg_id,coordinator,coordinator_generation,"
                "spec_id,surface,cycle,payload_hash,created_at,phase) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (saved['from_stream_id'], saved['session_generation'], 0, 'host-a:parent', 'parent-generation',
                 'spec_demo__item_00', 'rule-release', 1, 'fixture-commission-hash', 1, 'code')))
            server = assemble_server(store=store, sessions=sessions)
            peer = Peer('127.0.0.1')
            async def rpc(kind, **extra):
                return (await server._dispatch(json.dumps({'type': kind, 'request_id': 'lookup', **extra}),
                                                websocket=peer))[0]
            assert (await rpc('hello', from_stream_id='work-report-reader', stream_token='synthetic-reader-secret',
                             subscribe={'snapshot': False, 'mode': 'rpc'}))['type'] == 'ready'
            response = await rpc('work.report.get', report_id=saved['report_id'])
            expected_review = {k: review[k] for k in ('candidate_identity', 'reviewed_scope', 'gate_evidence_digest', 'commission_msg_id')}
            assert response.get('qa_review') == expected_review, {'response': response, 'saved': saved}
            assert response['qa_verdict'] == 'accept'
            assert response['target_sha'] == 'a' * 40
            assert response['session_generation'] == saved['session_generation']
            assert response['from_stream_id'] == saved['from_stream_id']
            assert set(response) == {'type', 'request_id', 'report_id', 'status', 'from_stream_id',
                'provenance_qualified_spec_ids', 'created_at', 'qa_verdict', 'target_sha',
                'session_generation', 'qa_review'}
            assert 'must-not-return' not in json.dumps(response)
            # Existing authenticated metadata readers keep their original response contract.
            legacy = await server._on_work_report_get({'type': 'work.report.get', 'report_id': saved['report_id'],
                                                       '_auth_context': {'operator_authenticated': True}})
            assert set(legacy) == {'type', 'report_id', 'status', 'from_stream_id',
                                  'provenance_qualified_spec_ids', 'created_at'}
            # Immutable generation, spec provenance and independent commission are required.
            for field, value in [('generation', 'other-generation'), ('spec_id', 'spec_demo__other'),
                                 ('coordinator', saved['from_stream_id']), ('phase', 'spec')]:
                prior = await store.submit(lambda conn: conn.execute(
                    'SELECT generation,spec_id,coordinator,phase FROM v2_qa_commissions').fetchone())
                await store.submit(lambda conn: conn.execute(f'UPDATE v2_qa_commissions SET {field}=?', (value,)))
                refused = await rpc('work.report.get', report_id=saved['report_id'])
                assert 'qa_review' not in refused
                await store.submit(lambda conn: conn.execute(f'UPDATE v2_qa_commissions SET {field}=?', (prior[field],)))
            await store.submit(lambda conn: conn.execute('DELETE FROM v2_qa_commissions'))
            assert 'qa_review' not in await rpc('work.report.get', report_id=saved['report_id'])
        finally:
            if server: await server.close()
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('change', [
    {'qa_review': None}, {'qa_review': {'reviewed_scope': 'legacy prose'}},
    {'qa_review': {'candidate_identity': 'c' * 40, 'reviewed_scope': 'scope', 'gate_evidence_digest': 'b' * 64}},
    {'qa_review': {'candidate_identity': 'a' * 40, 'reviewed_scope': '', 'gate_evidence_digest': 'b' * 64}},
    {'qa_review': {'candidate_identity': 'a' * 40, 'reviewed_scope': 'scope', 'gate_evidence_digest': 'bad'}},
    {'qa_review': {'candidate_identity': 'a' * 40, 'reviewed_scope': 'scope', 'gate_evidence_digest': 'b' * 64,
                   'commission_msg_id': True}},
])
def test_missing_or_malformed_qa_evidence_keeps_metadata_contract(change):
    async def run():
        store = Store(':memory:'); store.start()
        try:
            sessions = await setup(store)
            snapshot = await Ledger(store, sessions=sessions)._report_routing_snapshot('host-a:reporter')
            saved = await store.put_report(payload('legacy-qa', qa_verdict='accept', target_sha='a' * 40,
                extras=change), routing_snapshot=snapshot)
            server = assemble_server(store=store, sessions=sessions)
            response = await server._on_work_report_get({'type': 'work.report.get', 'report_id': saved['report_id'],
                '_auth_context': {'service_authenticated': True, 'service_actor': 'work-report-reader'}})
            assert set(response) == {'type', 'report_id', 'status', 'from_stream_id',
                                    'provenance_qualified_spec_ids', 'created_at'}
        finally:
            store.stop()
    asyncio.run(run())


def test_reader_projects_exact_advisor_accept_and_keeps_opaque_fields_private(tmp_path, monkeypatch):
    import hashlib
    from test_advisor_rule_forward import (
        _connection, admit, forward, operator, rule_fixture, rule_report, seat, SEAT_A, SEAT_B, WORDS,
    )

    token = tmp_path / "reader-token"
    token.write_text("synthetic-reader-secret")
    token.chmod(0o600)
    monkeypatch.setenv("PENTACLE_WORK_REPORT_READER_TOKEN_FILE", str(token))

    async def run():
        async with rule_fixture(tmp_path) as (h, envelope), operator(h, envelope) as socket:
            assert (await admit(socket))["type"] == "send.result"
            async with seat(h, SEAT_A) as fd, seat(h, SEAT_B) as advisor:
                assert (await forward(fd))["delivery_status"] == "delivered"
                report = rule_report()
                saved = await advisor("report", **report, details="Synthetic opaque review details.")
                assert saved["type"] == "report.ok"
                async with _connection(h.server) as reader:
                    assert (await reader.hello(from_stream_id="work-report-reader",
                        stream_token="synthetic-reader-secret", subscribe={"snapshot": False, "mode": "rpc"}
                    ))[0]["type"] == "ready"
                    response = await reader.rpc("work.report.get", report_id=report["report_id"])
                    assert response.get("advisor_rule_accept") == {
                        **report["extras"]["advisor_rule"],
                        "advisor_stream_id": SEAT_B, "advisor_generation": h.gen[SEAT_B],
                        "fd_stream_id": SEAT_A, "fd_generation": h.gen[SEAT_A], "fd_binding_revision": 0,
                        "operator_text_sha256": hashlib.sha256(WORDS.encode()).hexdigest(),
                    }
                    assert response["session_generation"] == h.gen[SEAT_B]
                    assert "details" not in response and "extras" not in response
                    ordinary = await advisor("work.report.get", report_id=report["report_id"])
                    assert ordinary["type"] == "work.report.get.ok"
                    assert "advisor_rule_accept" not in ordinary and "session_generation" not in ordinary

                    def corrupt_stamp(conn):
                        conn.execute("UPDATE v2_reports SET advisor_rule_accept=json_set("
                                     "advisor_rule_accept,'$.advisor_generation','invalid-other-generation') "
                                     "WHERE report_id=?", (report["report_id"],))
                        conn.commit()
                    await h.store.submit(corrupt_stamp)
                    corrupt = await reader.rpc("work.report.get", report_id=report["report_id"])
                    assert corrupt["type"] == "work.report.get.ok"
                    assert "advisor_rule_accept" not in corrupt and "session_generation" not in corrupt
    asyncio.run(run())


def test_advisor_accept_survives_restart_and_tell_retention(tmp_path, monkeypatch):
    import store as store_module
    from test_advisor_rule_forward import (
        _connection, admit, forward, operator, rule_fixture, rule_report, seat, SEAT_A, SEAT_B, TELL_ID, WORDS,
    )

    token = tmp_path / "reader-token"
    token.write_text("synthetic-reader-secret")
    token.chmod(0o600)
    monkeypatch.setenv("PENTACLE_WORK_REPORT_READER_TOKEN_FILE", str(token))

    async def run():
        report = rule_report()
        async with rule_fixture(tmp_path) as (h, envelope), operator(h, envelope) as socket:
            assert (await admit(socket))["type"] == "send.result"
            async with seat(h, SEAT_A) as fd, seat(h, SEAT_B) as advisor:
                assert (await forward(fd))["delivery_status"] == "delivered"
                assert (await advisor("report", **report))["type"] == "report.ok"
                stamp = (await h.store.get_report(report["report_id"], include_advisor_rule=True))["advisor_rule_accept"]
                monkeypatch.setattr(store_module, "TELL_RETENTION", 1)
                ordinary = await fd("tell", to_stream_id=SEAT_B, text="Synthetic retention sweep.",
                                    tell_id="fixture-expire-old-tell")
                assert ordinary["delivery_status"] == "delivered"
                expired = await h.store.get_tell_delivery(TELL_ID)
                assert expired is not None and "advisor_rule_tombstone" in expired
                assert "delivery" not in expired and "advisor_rule_intent" not in expired
                assert expired["reply"]["submission_confirmed"] is False
                assert WORDS not in json.dumps(expired, ensure_ascii=False)

                def prune_again(conn):
                    conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id=?", (TELL_ID,))
                    conn.commit()

                await h.store.submit(prune_again)
                assert await h.store.get_tell_delivery(TELL_ID) == expired
                assert (await forward(fd)).get("error_code") == "advisor_rule_event_unverified"
                assert (await forward(fd, body=WORDS + "edited")).get("error_code") == "tell_id_conflict"
                ordinary_reuse = await fd("tell", to_stream_id=SEAT_B, text=WORDS, tell_id=TELL_ID)
                assert ordinary_reuse.get("error_code") == "tell_id_conflict"
                assert len(h.tmux.inputs) == 2
                assert (await advisor("report", **report))["type"] == "report.ok"
                assert (await advisor("report", **rule_report("fixture-expired"))).get("error_code") == "advisor_rule_event_unverified"
                await h.rotate_fd()
                assert (await advisor("report", **report))["type"] == "report.ok"

        store = Store(str(tmp_path / "advisor-rules.db"))
        store.start()
        server = assemble_server(host="127.0.0.1", port=0, store=store)
        try:
            assert await store.get_tell_delivery(TELL_ID) == expired
            await server.bind()
            async with _connection(server) as reader:
                assert (await reader.hello(from_stream_id="work-report-reader",
                    stream_token="synthetic-reader-secret", subscribe={"snapshot": False, "mode": "rpc"}
                ))[0]["type"] == "ready"
                response = await reader.rpc("work.report.get", report_id=report["report_id"])
                assert response["advisor_rule_accept"] == stamp
        finally:
            await server.close()
            store.stop()

    asyncio.run(run())
