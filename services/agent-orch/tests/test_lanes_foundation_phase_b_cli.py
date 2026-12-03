"""Restricted publisher-reader entry points."""
import json
import os

import pytest

from agent_orch import work_report_cli
from test_report_consumer_install import load


@pytest.mark.parametrize("prefix", [("report", "get"), ("work", "seats"), ("work", "unattended")])
def test_case_10_reader_wrapper(monkeypatch, prefix):
    wrapper = load("report_consumer_cli")
    monkeypatch.setenv(wrapper.TOKEN, "synthetic-reader-secret")
    monkeypatch.setenv(wrapper.URL, "ws://test.invalid")
    monkeypatch.setenv("AGENT_ORCH_STREAM_TOKEN", "synthetic-seat-secret")
    monkeypatch.setenv("PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID", "example:assistant")

    def load_reader(*, seats):
        assert seats == (prefix == ("work", "seats"))
        def invoke(argv):
            assert os.environ[wrapper.TOKEN] == "synthetic-reader-secret"
            assert os.environ[wrapper.URL] == "ws://test.invalid"
            assert "AGENT_ORCH_STREAM_TOKEN" not in os.environ
            assert "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID" not in os.environ
            assert argv == ["--json", "--timeout", "1", "--", "spec_demo__item"]
            return 17
        return invoke

    monkeypatch.setattr(wrapper, "_load_reader", load_reader)
    argv = [*prefix, "--json", "--timeout", "1", "--", "spec_demo__item"]
    assert wrapper.main(argv) == (17 if prefix != ("work", "unattended") else 2)


@pytest.mark.parametrize("reply,code", [
    ({"type": "work.item.seats.ok", "known": True, "seats": [{"stream_id": "example:seat", "role": "lead"}]}, 0),
    ({"type": "work.item.seats.ok", "known": False, "seats": []}, 0),
    ({"type": "work.item.seats.error", "error_code": "unavailable"}, 1),
])
def test_case_10_reader_command(monkeypatch, capsys, reply, code):
    async def read(config, spec_id, *, timeout):
        assert spec_id == "spec_demo__item" and timeout == 2
        return {**reply, "request_id": "read"}

    monkeypatch.setattr(work_report_cli, "get_item_seats", read, raising=False)
    monkeypatch.setattr(work_report_cli, "load_config", lambda: object())
    assert work_report_cli.seats_main(["--json", "--timeout", "2", "--", "spec_demo__item"]) == code
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.splitlines() == [json.dumps({**reply, "request_id": "read"}, separators=(",", ":"))]


@pytest.mark.parametrize("verb,field,lookup", [
    ("work.report.get", "report_id", "get_report"),
    ("work.item.seats", "spec_id", "get_item_seats"),
])
def test_case_10_reader_transport_uses_only_the_fixed_credential(monkeypatch, verb, field, lookup):
    import asyncio
    from types import SimpleNamespace

    monkeypatch.setenv(work_report_cli.TOKEN_ENV, "synthetic-reader-secret")
    monkeypatch.setenv("AGENT_ORCH_STREAM_TOKEN", "unused-seat-secret")
    monkeypatch.setenv("AGENT_ORCH_TOKEN", "unused-operator-secret")
    frames = []

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def send(self, body):
            frames.append(json.loads(body))

    async def response(sock, request_id, *, prefix, deadline):
        assert prefix == verb and request_id == frames[1]["request_id"]
        return {"type": f"{verb}.ok", "request_id": request_id}

    def connect(url, **kwargs):
        assert url == "ws://fixture.invalid"
        return Socket()

    monkeypatch.setattr(work_report_cli.wsclient.websockets, "connect", connect)
    monkeypatch.setattr(work_report_cli.wsclient, "_read_rpc_response", response)
    config = SimpleNamespace(ws_url="ws://fixture.invalid", host_id="fixture")
    result = asyncio.run(getattr(work_report_cli, lookup)(config, "example", timeout=2))
    assert result["type"] == f"{verb}.ok", result
    assert len(frames) == 2 and frames[0]["type"] == "hello"
    assert frames[0]["from_stream_id"] == "work-report-reader"
    assert frames[0]["stream_token"] == "synthetic-reader-secret"
    assert frames[1] == {"type": verb, "request_id": result["request_id"], field: "example"}
