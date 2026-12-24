"""A changed handoff after a refusal sends the new request under its own key.

An unchanged retry still replays the exact cached request. The daemon decides
whether an earlier attempt may have made a seat; when it refuses, the cached
request stays as it was.
"""
from __future__ import annotations

import json
from argparse import Namespace

import pytest

from agent_orch import cli
from agent_orch.config import Config

REFUSED = {"type": "spawn.error", "ok": False, "error_code": "account_pool_blocked"}
UNPROVED = {"type": "spawn.error", "ok": False, "error_code": "handoff_replacement_unproved", "earlier_key": "k",
            "next_action": "The source stays open on its current account. Escalate to the release owner."}


def _args(**overrides):
    data = {"objective": "Rotate the lead", "workspace": None, "provider": "claude", "model": None,
            "effort": None, "host": "node-b", "role": None, "phase": None, "visibility": None, "parent": None,
            "handoff": True, "confirm_model_change": False, "initial_prompt": "short prompt",
            "initial_prompt_file": None, "timeout": 1.0}
    data.update(overrides)
    return Namespace(**data)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_ORCH_MEMORY_REPO", str(tmp_path))
    config = Config("ws://test", "tok", "node-b", tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda: config)
    monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _config: "node-b:old")
    monkeypatch.setattr(cli, "_handoff_source_row", lambda *_a, **_k: {
        "stream_id": "node-b:old", "provider": "claude", "effective_model": "claude-opus-5-5",
        "effective_effort": "high", "role": "lead"})
    sent: list[dict] = []
    replies: list[dict] = []

    async def fake_spawn_once(_config, payload, timeout):
        sent.append(dict(payload))
        reply = replies.pop(0) if replies else {"type": "spawn.ok", "stream_id": "node-b:new",
                                                "session": {"stream_id": "node-b:new"}}
        return {**reply, "request_id": payload["request_id"]}

    monkeypatch.setattr(cli, "spawn_once", fake_spawn_once)
    return config, sent, replies


def _cached(config):
    return json.loads(cli._handoff_request_path(config, "node-b:old").read_text())


def test_changed_account_after_refusal_sends_the_new_request(env):
    config, sent, replies = env
    replies.append(REFUSED)
    assert cli.spawn(_args(account="blocked")) == 1
    assert cli.spawn(_args(account="other")) == 0
    first, corrected = sent
    assert corrected["account"] == "other"
    assert corrected["idempotency_key"] != first["idempotency_key"]
    assert "supersedes_idempotency_keys" not in corrected
    assert _cached(config)["payload"]["idempotency_key"] == corrected["idempotency_key"]


def test_unchanged_retry_replays_the_exact_request(env):
    config, sent, replies = env
    replies.extend([REFUSED, REFUSED])
    assert cli.spawn(_args(account="blocked")) == 1
    assert cli.spawn(_args(account="blocked", request_id=None)) == 1
    first, retry = sent
    assert {k: v for k, v in retry.items() if k != "request_id"} == {k: v for k, v in first.items() if k != "request_id"}


def test_replayed_handoff_repeats_its_warnings_on_stderr(env, capsys):
    _, sent, replies = env
    replies.extend([REFUSED, {"type": "spawn.ok", "stream_id": "node-b:new", "session": {"stream_id": "node-b:new"},
                              "warnings": ["Fixture text."]}])
    assert cli.spawn(_args(account="blocked")) == 1
    capsys.readouterr()
    assert cli.spawn(_args(account="blocked", request_id=None)) == 0
    assert len(sent) == 2 and "agent-orch spawn: warning: Fixture text.\n" in capsys.readouterr().err


def test_each_further_change_gets_its_own_key(env):
    config, sent, replies = env
    replies.extend([REFUSED, REFUSED])
    assert cli.spawn(_args(account="a")) == 1
    assert cli.spawn(_args(account="b")) == 1
    assert cli.spawn(_args(account="c")) == 0
    assert [payload["account"] for payload in sent] == ["a", "b", "c"]
    assert len({payload["idempotency_key"] for payload in sent}) == 3


def test_explicit_new_key_sends_the_request(env):
    config, sent, replies = env
    replies.append(REFUSED)
    assert cli.spawn(_args(account="blocked")) == 1
    assert cli.spawn(_args(account="blocked", idempotency_key="fresh")) == 0
    assert sent[1]["idempotency_key"] == "fresh"


def test_unproved_replacement_keeps_the_cache_and_names_the_release_owner(env, capsys):
    config, sent, replies = env
    replies.extend([{"type": "spawn.ok", "state": "starting", "stream_id": "node-b:new"}, UNPROVED])
    assert cli.spawn(_args(account="first")) == 0
    before = _cached(config)
    assert cli.spawn(_args(account="other")) == 1
    assert _cached(config) == before
    assert "release owner" in capsys.readouterr().err
    # The unchanged original still replays exactly.
    assert cli.spawn(_args(account="first")) == 0
    assert {k: v for k, v in sent[2].items() if k != "request_id"} == before["payload"]


@pytest.mark.parametrize("flag", ["idempotency_key", "request_id"])
def test_same_explicit_key_with_changed_request_is_refused_without_sending(env, capsys, flag):
    config, sent, replies = env
    replies.append(REFUSED)
    assert cli.spawn(_args(account="blocked", **{flag: "same"})) == 1
    before = _cached(config)
    assert sent[0]["idempotency_key"] == "same"
    assert cli.spawn(_args(account="other", **{flag: "same"})) == 1
    assert len(sent) == 1 and _cached(config) == before
    assert "idempotency_key_conflict" in capsys.readouterr().err


def test_dead_successor_on_a_handoff_names_the_release_owner(env, capsys):
    config, sent, replies = env
    replies.append({"type": "spawn.error", "ok": False, "error_code": "replayed_stream_dead",
                    "stream_id": "node-b:new", "dead_reason": "pane_gone"})
    assert cli.spawn(_args(account="first")) == 1
    err = capsys.readouterr().err
    assert "release owner" in err and "new --idempotency-key" not in err


def test_two_seats_sending_the_same_handoff_get_different_keys(env, monkeypatch):
    config, sent, replies = env
    assert cli.spawn(_args(account="a")) == 0
    monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _config: "node-b:other")
    monkeypatch.setattr(cli, "_handoff_source_row", lambda *_a, **_k: {
        "stream_id": "node-b:other", "provider": "claude", "effective_model": "claude-opus-5-5",
        "effective_effort": "high", "role": "lead"})
    assert cli.spawn(_args(account="a")) == 0
    assert sent[0]["idempotency_key"] != sent[1]["idempotency_key"]


def test_fresh_request_id_on_an_unchanged_retry_replays_the_stored_key(env, monkeypatch):
    config, sent, replies = env
    replies.append({"type": "spawn.ok", "state": "starting", "stream_id": "node-b:new"})
    assert cli.spawn(_args(account="a")) == 0

    def no_snapshot(*_a, **_k):
        raise AssertionError("an unchanged retry must not read the fleet snapshot")

    monkeypatch.setattr(cli, "_handoff_source_row", no_snapshot)
    assert cli.spawn(_args(account="a", request_id="wrapper-2")) == 0
    first, retry = sent
    assert retry["request_id"] == "wrapper-2"
    assert {k: v for k, v in retry.items() if k != "request_id"} == {k: v for k, v in first.items() if k != "request_id"}


def test_any_definitive_refusal_of_a_changed_request_restores_the_cache(env):
    config, sent, replies = env
    replies.extend([{"type": "spawn.ok", "state": "starting", "stream_id": "node-b:new"},
                    {"type": "spawn.error", "ok": False, "error_code": "actor_generation_changed"}])
    assert cli.spawn(_args(account="first")) == 0
    before = _cached(config)
    assert cli.spawn(_args(account="other")) == 1
    assert _cached(config) == before
    assert cli.spawn(_args(account="first")) == 0
    assert sent[2]["idempotency_key"] == sent[0]["idempotency_key"]


def test_restore_keeps_a_newer_entry(env, monkeypatch):
    config, sent, replies = env
    replies.append(REFUSED)
    assert cli.spawn(_args(account="first")) == 1
    newer = {"source_stream_id": "node-b:old", "intent": "newer",
             "payload": {"handoff_from_stream_id": "node-b:old", "idempotency_key": "newer-key"}}
    real = cli.spawn_once

    async def racing(config_, payload, timeout):
        reply = await real(config_, payload, timeout)
        cli._write_handoff_entry(config, "node-b:old", newer)  # another invocation wrote meanwhile
        return {"type": "spawn.error", "ok": False, "error_code": "actor_generation_changed",
                "request_id": payload["request_id"]}

    monkeypatch.setattr(cli, "spawn_once", racing)
    assert cli.spawn(_args(account="other")) == 1
    assert _cached(config) == newer
