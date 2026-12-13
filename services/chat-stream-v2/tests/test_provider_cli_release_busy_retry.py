"""Helper release actions retry a busy host lock instead of failing the upgrade operation.

The helper takes its host lock before any release action runs, so ``account_busy``
means nothing happened on the host and the same call can be sent again.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from account_executor import AccountExecutor, RELEASE_BUSY_DELAYS
from provider_accounts import AccountError


def executor(outcomes, slept):
    calls = []

    class Hosts:
        async def run_command(self, host, *argv, timeout):
            calls.append(argv[2])
            outcome = outcomes.pop(0) if outcomes else "ok"
            return (0 if outcome == "ok" else 1), json.dumps({"outcome": outcome})

    async def sleep(seconds):
        slept.append(seconds)

    runtime = SimpleNamespace(policy={"executors": {"host-a": {"python": "/fixture/python", "script": "/fixture/host.py"}}})
    return AccountExecutor(runtime, Hosts(), sleep=sleep), calls


@pytest.mark.parametrize("action", ["release-stage", "release-select", "services-stop", "services-start"])
def test_a_busy_host_lock_is_retried_until_the_action_runs(action):
    slept = []
    subject, calls = executor(["account_busy", "account_busy", "ok"], slept)
    result = asyncio.run(subject.release("host-a", "claude", action, "op-1", alias="primary", version="2.1.346",
                                         platform="darwin-arm64"))
    assert result == {"outcome": "ok"}
    assert calls == [action] * 3
    assert slept == list(RELEASE_BUSY_DELAYS[:2])


def test_a_lock_that_stays_busy_fails_after_the_bounded_retries():
    slept = []
    subject, calls = executor(["account_busy"] * (len(RELEASE_BUSY_DELAYS) + 5), slept)
    with pytest.raises(AccountError) as raised:
        asyncio.run(subject.release("host-a", "claude", "release-stage", "op-1", version="2.1.346",
                                    platform="darwin-arm64"))
    assert raised.value.detail == "account_busy"
    assert len(calls) == len(RELEASE_BUSY_DELAYS) + 1
    assert slept == list(RELEASE_BUSY_DELAYS)
    assert sum(RELEASE_BUSY_DELAYS) <= 120


def test_other_failures_are_not_retried():
    slept = []
    subject, calls = executor(["release_verifier_unavailable"], slept)
    with pytest.raises(AccountError) as raised:
        asyncio.run(subject.release("host-a", "claude", "release-stage", "op-1", version="2.1.346",
                                    platform="darwin-arm64"))
    assert raised.value.detail == "release_verifier_unavailable"
    assert calls == ["release-stage"] and slept == []
