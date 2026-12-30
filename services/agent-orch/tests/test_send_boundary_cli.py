from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import json
import os
from pathlib import Path

import pytest

from agent_orch import cli, send_boundary as b, wsclient as w
from send_boundary_capture import Connection, Socket

CASES = json.loads((Path(__file__).parent / "fixtures/send_boundary/dispatch_cases.json").read_text())


def parser_leaves(parser, prefix=()):
    subs = next((action for action in parser._actions if isinstance(action, argparse._SubParsersAction)), None)
    if subs:
        for name, child in subs.choices.items():
            yield from parser_leaves(child, prefix + (name,))
    else:
        yield " ".join(prefix), parser.get_default("func")


def test_dispatch_table_covers_parser_and_preargparse_report_route():
    leaves = dict(parser_leaves(cli.build_parser()))
    assert set(leaves) | {"report get", "work wait-check"} == {row["command"] for row in CASES}
    for row in CASES:
        assert bool(row.get("network_entry")) != bool(row.get("not_applicable"))
        if row["command"] in leaves:
            fn = leaves[row["command"]]
            assert row["handler"] == fn.__module__ + "." + fn.__name__


@pytest.mark.parametrize("row", [row for row in CASES if row["network_entry"]], ids=lambda row: row["command"])
def test_every_network_dispatch_translates_only_service_error(monkeypatch, tmp_path, capsys, row):
    identity = row.get("identity", "amaterasu:wmi-pg-dailybackup")
    monkeypatch.setattr(os, "environ", {
        "HOME": str(tmp_path), "AGENT_ORCH_HOST_ID": "fixture",
        "AGENT_ORCH_STREAM_ID": identity,
        "AGENT_ORCH_STREAM_TOKEN_FILE": str(tmp_path / "missing-service-file"),
        "AGENT_ORCH_TOKEN": "OPERATOR-must-not-appear",
    })
    # Only source metadata and harmless local-admin test data are provisioned.
    runtime = tmp_path / ".agent-orch"
    runtime.mkdir()
    admin = tmp_path / ".config/pentacle-stream/local-admin.token"
    admin.parent.mkdir(parents=True)
    admin.write_text("ADMIN-sentinel".ljust(64, "0"))
    admin.chmod(0o600)
    item = tmp_path / "work/backlog/fixture__triage"
    item.mkdir(parents=True)
    (item / "spec.md").write_text("---\nid: spec_fixture__triage\ntitle: Fixture\nstatus: backlog\ntags:\n- triage\n---\nFixture\n")
    (item / "summary.md").write_text("---\nid: work_fixture__triage\ntitle: Fixture\nstatus: backlog\n---\nFixture\n")
    file = tmp_path / "fixture.txt"
    file.write_text("fixture")
    json_file = tmp_path / "fixture.json"
    json_file.write_text("{}")
    png = tmp_path / "fixture.png"
    png.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=="))
    values = {"__FILE__": str(file), "__PNG__": str(png), "__JSON__": str(json_file), "__ROOT__": str(tmp_path)}
    argv = [values.get(arg, arg) for arg in row["argv"]]
    if row["command"] == "work retire-observation":
        import io
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
            "spec_id": "spec_fixture__observation", "expected": {}, "revisions": {}, "next_action": "Compare."})))
    if row["command"] == "thread-ledger thread update":
        import io
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b'[{"kind":"progress","outcome":"Done"}]')))
    if row["command"] == "send-design-link":
        # Supply a local recorded image while the real command exercises its RPC boundary.
        digest = hashlib.sha256(png.read_bytes()).hexdigest()

        def recorded_preview(project, design, view):
            return png, digest, {
                "dashboard": "design",
                "target": {"project_id": project, "design_id": design, "view_id": view},
                "title": "Fixture screen",
                "subtitle": "Fixture board",
                "revision_id": "a" * 64,
            }

        monkeypatch.setattr(cli, "_resolve_design_preview", recorded_preview)
    sockets, hits = [], []
    async def boundary(*args, **kwargs):
        hits.append(True)
        # Inject at the real send boundary, after the real command, RPC
        # builder and connection path have run. No outbound frame is emitted.
        raise b.ServiceCredentialUnavailable(b.resolve_outbound_identity())
    # Imported boundary references in both real transport modules are patched,
    # rather than replacing any command, dispatcher, or RPC entry function.
    monkeypatch.setattr(w, "send_frame", boundary)
    monkeypatch.setattr(w, "send_uncredentialed", boundary)
    from agent_orch import work_report_cli
    monkeypatch.setattr(work_report_cli, "send_frame", boundary)
    def connect(*a, **kw):
        socket = Socket()
        sockets.append(socket)
        return Connection(socket)
    monkeypatch.setattr(w.websockets, "connect", connect)
    try:
        result = cli.main(argv)
    finally:
        import asyncio
        for socket in sockets:
            asyncio.run(socket.close())
    output = capsys.readouterr()
    assert hits or row["command"] == "dashboard transfer-owner", (row, result, output)
    assert not any(socket.raw for socket in sockets)
    assert "sentinel" not in output.out + output.err
    assert "OPERATOR-must-not-appear" not in output.out + output.err
    if row["command"] == "fetch-attachments":
        assert result == 1
        assert not output.err
        assert json.loads(output.out) == {"error": "The attachment could not be retrieved."}
    elif row["command"] in {"report get", "work wait-check"}:
        assert result == 1
        assert not output.err
        assert json.loads(output.out)["error_code"] == "unavailable"
    else:
        assert result == 2, (row, output)
        assert not output.out
        assert len(output.err.splitlines()) == 1
        assert "service credential unavailable" in output.err
        assert identity in output.err
        if b.is_scheduled_job_identity(identity):
            assert "AGENT_ORCH_STREAM_TOKEN_FILE" in output.err
            assert str(tmp_path / "missing-service-file") not in output.err
        else:
            assert str(tmp_path / "missing-service-file") in output.err


@pytest.mark.parametrize("apply", [False, True], ids=["preview", "apply"])
def test_assistant_owed_reconcile_dispatch(monkeypatch, tmp_path, capsys, apply):
    monkeypatch.setattr(os, "environ", {
        "HOME": str(tmp_path), "AGENT_ORCH_HOST_ID": "fixture",
        "AGENT_ORCH_STREAM_ID": "fixture:desk", "AGENT_ORCH_WS_URL": "ws://127.0.0.1:8765",
        "AGENT_ORCH_STREAM_TOKEN": "synthetic-seat-token",
    })
    mapping = {
        "owed-0123456789ab": {
            "thread_id": "fixture-home", "opening": "fixture-opening",
            "publication": "fixture-publication", "due": "2035-04-01T13:00:00Z",
        },
    }
    path = tmp_path / "legacy-promises.json"
    path.write_text(json.dumps(mapping))
    socket = Socket()
    monkeypatch.setattr(w.websockets, "connect", lambda *args, **kwargs: Connection(socket))
    argv = ["assistant", "owed", "reconcile", "--home-thread-id", "fixture-home", "--mapping-file", str(path)]
    expected = {"type": "assistant.owed.reconcile", "home_thread_id": "fixture-home", "mapping": mapping}
    if apply:
        digest = "a" * 64
        argv += ["--apply-digest", digest]
        expected["apply_digest"] = digest

    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["type"] == "assistant.owed.reconcile.ok"
    hello, frame = [item for raw in socket.raw if (item := json.loads(raw))["type"] != "pong"]
    assert hello["from_stream_id"] == "fixture:desk"
    assert hello["stream_token"] == "synthetic-seat-token"
    assert frame.pop("request_id").startswith("assistant-")
    assert frame == expected
    assert socket.closed


def test_command_local_catches_do_not_swallow_service_error():
    # Audit every package catch, including command modules imported by the CLI.
    # Reader's intentionally isolated JSON translator is the sole exception.
    for module in ("cli", "work_lane_cli", "work_project_cli", "screen_cli", "external_work_cli"):
        tree = ast.parse((Path(cli.__file__).parent / (module + ".py")).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Try):
                generic = next((i for i, handler in enumerate(node.handlers) if handler.type and ast.unparse(handler.type) == "Exception"), None)
                if generic is not None:
                    assert any(handler.type and ast.unparse(handler.type) == "ServiceCredentialUnavailable" for handler in node.handlers[:generic]), (module, node.lineno)


def test_service_error_diagnostic_is_one_sanitized_line(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_ORCH_STREAM_TOKEN_FILE", "fixture\npath\r")
    assert cli._service_credential_error(b.ServiceCredentialUnavailable(b.OutboundIdentity("service", "altum-bot-cd"))) == 2
    assert len(capsys.readouterr().err.splitlines()) == 1


@pytest.mark.parametrize("fields, code", [
    ({"submission_confirmed": True, "tell_id": "scheduled-warning-" + "1" * 64}, 1),
    ({"status": "accepted"}, 1),
    ({"status": "accepted", "notice_id": "scheduled-warning-" + "1" * 64}, 1),
    ({"status": "accepted", "notice_id": "scheduled-warning-" + hashlib.sha256(
        b'["scheduled-job:fixture","operation-refused","2030-01-01T00:00:00Z","receipts/fixture.json"]',
    ).hexdigest()}, 0),
])
def test_job_warning_requires_a_durable_receipt(monkeypatch, capsys, fields, code):
    monkeypatch.setattr(os, "environ", {"AGENT_ORCH_STREAM_ID": "scheduled-job:fixture"})

    async def unproven(*args, **kwargs):
        return {"type": "scheduled_job.warning.ok", **fields}

    monkeypatch.setattr(w, "scheduled_job_warning_once", unproven)
    result = cli.main(["job-warning", "--fault", "operation-refused", "--when", "2030-01-01T00:00:00Z",
                       "--count", "1", "--receipt", "receipts/fixture.json"])
    assert result == code
    assert ("scheduled_job.warning.ok" in capsys.readouterr().out) == (code == 0)


def test_heartbeat_ping_uses_only_native_loopback_without_credentials(monkeypatch, tmp_path, capsys):
    socket = Socket()
    destinations = []

    def connect(url, **kwargs):
        destinations.append(url)
        return Connection(socket)

    monkeypatch.setattr(w.websockets, "connect", connect)
    monkeypatch.setenv("AGENT_ORCH_TOKEN", "fixture-operator-secret")
    monkeypatch.setenv("AGENT_ORCH_STREAM_TOKEN", "fixture-seat-secret")
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "fixture:lead")
    receipt = tmp_path / "run.json"
    current = {"id": "fixture", "at": 1, "outcome": "not_due", "reason": "off"}
    receipt.write_text(json.dumps(current))
    args = ["heartbeat", "ping", "--current", str(receipt), "--url"]
    assert cli.main([*args, "ws://example.invalid:1"]) == 2
    assert cli.main([*args, "ws://fixture:credential@127.0.0.1:1"]) == 2
    assert destinations == []
    assert cli.main([*args, "ws://127.0.0.1:1"]) == 0
    assert destinations == ["ws://127.0.0.1:1"]
    wire, = map(json.loads, socket.raw)
    assert wire == {"type": "heartbeat.ping", "request_id": wire["request_id"],
                    "current": current, "pending": [], "outage": None}
    assert json.loads(capsys.readouterr().out)["type"] == "heartbeat.ping.ok"
