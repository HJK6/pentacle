"""Every warning credential comes from the scheduled job enrollment."""

import asyncio
import json

import pytest

from test_outbound_notices import _stored_notice
from test_scheduled_job_tell import hello, warning
from test_wmi_brief_digest_ingress import DigestHarness
from test_wmi_brief_tell_principal import COMPOSITE, OPS, Peer, dispatch


def private_file(path, content):
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.mark.parametrize("role", ["brief", "account-watcher"])
def test_other_producer_config_does_not_enroll_a_scheduled_job(tmp_path, monkeypatch, role):
    token_path = str(private_file(tmp_path / "credential", "fixture-other-service"))
    if role == "brief":
        actor = "scheduled-job:wmi-daily-brief"
        key = "PENTACLE_WMI_BRIEF_PRODUCER_CONFIG"
        config = {"stream_id": actor, "token_file": token_path,
                  "composite_stream_id": COMPOSITE, "ops_stream_id": OPS}
    else:
        actor = "scheduled-job:account-watcher"
        key = "PENTACLE_PROVIDER_ACCOUNT_POLICY"
        config = {"watchers": {actor: {"host": "scheduled-job", "token_file": token_path}}}
    monkeypatch.setenv(key, str(private_file(tmp_path / "service.json", json.dumps(config))))
    monkeypatch.delenv("PENTACLE_SCHEDULED_JOB_PRODUCERS_CONFIG", raising=False)

    async def run():
        async with DigestHarness(tmp_path / "auth.db") as harness:
            reply = await dispatch(harness.server, Peer(), hello(actor, "fixture-other-service"))
            assert reply["error_code"] == "system_producer_auth_required", reply

    asyncio.run(run())


def test_enrolled_identity_with_another_role_suffix_retains_job_scope(tmp_path, monkeypatch):
    actor = "scheduled-job:wmi-daily-brief"
    token = "fixture-job-credential"
    path = private_file(tmp_path / "credential", token)
    config = private_file(tmp_path / "enrollment.json", json.dumps({actor: str(path)}))
    monkeypatch.setenv("PENTACLE_SCHEDULED_JOB_PRODUCERS_CONFIG", str(config))
    monkeypatch.delenv("PENTACLE_WMI_BRIEF_PRODUCER_CONFIG", raising=False)

    async def run():
        async with DigestHarness(tmp_path / "warnings.db") as harness:
            harness.sessions.assistant.front_desk = harness.composite
            peer = Peer()
            assert (await dispatch(harness.server, peer, hello(actor, token)))["type"] == "ready"
            reply = await dispatch(harness.server, peer, warning(actor, token))
            assert reply["type"] == "scheduled_job.warning.ok", reply
            assert reply["status"] == "accepted"
            assert (await _stored_notice(harness.store, reply["notice_id"]))["source_stream_id"] == actor
            assert not harness.tmux.pastes

    asyncio.run(run())
