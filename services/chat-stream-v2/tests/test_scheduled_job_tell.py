"""A scheduled service can deliver exactly one warning to the private desk."""

import asyncio
import json

import pytest

from test_outbound_notices import _stored_notice
from test_wmi_brief_digest_ingress import DigestHarness
from test_wmi_brief_tell_principal import FD, Peer, dispatch


WARNING = "scheduled_job.warning"
WHEN = "2026-12-27T10:00:00Z"


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    actors = {"scheduled-job:storage-observer": "fixture-storage-token",
              "scheduled-job:mail-dispatcher": "fixture-mail-token"}
    enrollment = {}
    for actor, token in actors.items():
        path = tmp_path / actor.partition(":")[2]
        path.write_text(token, encoding="utf-8")
        path.chmod(0o600)
        enrollment[actor] = str(path)
    config = tmp_path / "enrollment.json"
    config.write_text(json.dumps(enrollment), encoding="utf-8")
    config.chmod(0o600)
    monkeypatch.setenv("PENTACLE_SCHEDULED_JOB_PRODUCERS_CONFIG", str(config))
    return actors


def hello(actor, token):
    return {"type": "hello", "from_stream_id": actor, "stream_token": token,
            "subscribe": {"snapshot": False, "mode": "rpc"}}


def warning(actor, token, **changes):
    return {"type": WARNING, "request_id": "fixture-request", "from_stream_id": actor,
            "stream_token": token, "fault": "operation-refused", "when": WHEN,
            "count": 1, "receipt": "receipts/run-001.json", **changes}


@pytest.mark.parametrize("job", ["storage-observer", "mail-dispatcher"])
def test_refusal_then_one_verified_warning(jobs, tmp_path, job):
    async def run():
        actor = f"scheduled-job:{job}"
        async with DigestHarness(tmp_path / "warnings.db") as harness:
            harness.sessions.assistant.front_desk = harness.composite
            invalid = Peer()
            refused = await dispatch(harness.server, invalid, hello(actor, "refused-token"))
            assert refused["type"] != "ready", refused
            assert not harness.tmux.pastes

            peer = Peer()
            ready = await dispatch(harness.server, peer, hello(actor, jobs[actor]))
            assert ready["type"] == "ready", ready
            accepted = await dispatch(harness.server, peer, warning(actor, jobs[actor]))
            assert accepted["type"] == f"{WARNING}.ok", accepted
            assert accepted["status"] == "accepted"
            assert not harness.tmux.pastes

            retry = warning(actor, jobs[actor], request_id="retry-request")
            again = await dispatch(harness.server, peer, retry)
            assert again["notice_id"] == accepted["notice_id"]
            assert not harness.tmux.pastes

            row = await _stored_notice(harness.store, accepted["notice_id"])
            assert row["source_stream_id"] == actor
            assert row["recipient_stream_id"] == harness.composite.config.stream_id

    asyncio.run(run())


def test_job_cannot_target_a_seat_or_use_operator_commands(jobs, tmp_path):
    async def run():
        actor, token = next(iter(jobs.items()))
        async with DigestHarness(tmp_path / "warnings.db") as harness:
            harness.sessions.assistant.front_desk = harness.composite
            peer = Peer()
            assert (await dispatch(harness.server, peer, hello(actor, token)))["type"] == "ready"
            frame = warning(actor, token)
            for invalid in (
                {**frame, "to_stream_id": FD},
                {**frame, "text": "outside content"},
                {**frame, "receipt": "../unrelated"},
                {**frame, "count": True},
                {**frame, "type": "tell"},
                {**frame, "type": "notification.create"},
                {**frame, "type": "assistant.publish"},
                {**frame, "type": "spawn"},
                {**frame, "type": "close"},
            ):
                result = await dispatch(harness.server, peer, invalid)
                assert not result["type"].endswith(".ok"), result
            assert not harness.tmux.pastes

    asyncio.run(run())


def test_warning_survives_when_desk_is_unbound(jobs, tmp_path):
    async def run():
        path = tmp_path / "queue.db"
        actor, token = next(iter(jobs.items()))
        async with DigestHarness(path, bound=False) as harness:
            harness.sessions.assistant.front_desk = harness.composite
            peer = Peer()
            assert (await dispatch(harness.server, peer, hello(actor, token)))["type"] == "ready"
            accepted = await dispatch(harness.server, peer, warning(actor, token))
            assert accepted["status"] == "accepted"
            notice_id = accepted["notice_id"]
            assert await harness.store.claim_outbound_notice(notice_id, owner="fixture", lease_s=20) is None
            assert (await _stored_notice(harness.store, notice_id))["attempts"] == 0
            assert not await harness.store.claim_composite_tells(name=harness.composite.config.name)
            assert not harness.tmux.pastes

        async with DigestHarness(path) as harness:
            harness.sessions.assistant.front_desk = harness.composite
            peer = Peer()
            assert (await dispatch(harness.server, peer, hello(actor, token)))["type"] == "ready"
            replayed = await dispatch(harness.server, peer, warning(actor, token))
            assert replayed["notice_id"] == notice_id
            claimed = await harness.store.claim_outbound_notice(notice_id, owner="fixture", lease_s=20, force=True)
            assert claimed["recipient_stream_id"] == FD
            assert not harness.tmux.pastes

    asyncio.run(run())


def test_jobs_have_separate_fault_keys_and_rate_budgets(jobs, tmp_path):
    async def run():
        async with DigestHarness(tmp_path / "rates.db") as harness:
            harness.sessions.assistant.front_desk = harness.composite
            (first, first_token), (second, second_token) = jobs.items()
            peer = Peer()
            assert (await dispatch(harness.server, peer, hello(first, first_token)))["type"] == "ready"
            accepted = []
            for number in range(6):
                result = await dispatch(harness.server, peer, warning(
                    first, first_token, request_id=f"warning-{number}", receipt=f"receipts/{number}.json",
                ))
                assert result["type"] == f"{WARNING}.ok", result
                accepted.append(result["notice_id"])
            limited = await dispatch(harness.server, peer, warning(first, first_token, receipt="receipts/6.json"))
            assert limited["error_code"] == "system_producer_rate_limited"

            other = Peer()
            denied = await dispatch(harness.server, other, hello(second, first_token))
            assert denied["type"] != "ready"
            other = Peer()
            assert (await dispatch(harness.server, other, hello(second, second_token)))["type"] == "ready"
            distinct = await dispatch(harness.server, other, warning(second, second_token, receipt="receipts/0.json"))
            assert distinct["type"] == f"{WARNING}.ok", distinct
            assert distinct["notice_id"] not in accepted
            assert not harness.tmux.pastes

    asyncio.run(run())


def test_job_enrollment_revocation_and_unknown_identity_fail_closed(jobs, tmp_path):
    async def run():
        actor, token = next(iter(jobs.items()))
        async with DigestHarness(tmp_path / "revoke.db") as harness:
            harness.sessions.assistant.front_desk = harness.composite
            missing = "scheduled-job:unregistered"
            unknown = await dispatch(harness.server, Peer(), hello(missing, token))
            assert unknown["error_code"] == "system_producer_auth_required"
            peer = Peer()
            assert (await dispatch(harness.server, peer, hello(actor, token)))["type"] == "ready"
            (tmp_path / actor.partition(":")[2]).chmod(0o640)
            revoked = await dispatch(harness.server, peer, warning(actor, token))
            assert revoked["error_code"] == "system_producer_auth_required"
            assert not harness.tmux.pastes

    asyncio.run(run())
