"""CLI schedule insertion keeps requested fields separate from resolved defaults."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from _shared.spawn_profiles import catalog
from sessions import VerbError
from test_account_schedule_journey import fixture


def cli_schedule_payload(monkeypatch, tmp_path, provider, **flags):
    from agent_orch import cli
    from agent_orch.config import Config
    captured = {}
    config = Config(ws_url='ws://unused', token='', host_id='localhost', runtime_dir=tmp_path / 'runtime',
                    memory_repo_path=None)
    monkeypatch.setattr(cli, 'load_config', lambda: config)
    monkeypatch.setattr(cli, 'discover_leader_stream_id_short', lambda _config: None)

    async def schedule_once(_config, payload, timeout):
        captured['payload'] = dict(payload)
        return {'type': 'schedule.insert.ok', 'schedule': {}}

    monkeypatch.setattr(cli, 'schedule_once', schedule_once)
    from test_qa_dispatch_counter import SPEC
    args = SimpleNamespace(objective='Scheduled start', provider=provider, host=None, role=None, phase=None,
                           spec_id=SPEC, visibility=None, parent=None, handoff=False, resume=None, top_level=True,
                           at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), delay=None,
                           initial_prompt='native user prompt', initial_prompt_file=None, timeout=1.0,
                           self_close_on_completion=None, **{'model': None, 'effort': None, **flags})
    cli.spawn(args)
    return {k: v for k, v in captured["payload"].items()
            if k not in ("type", "request_id", "from_stream_id", "created_by_stream_id", "stream_token")}


@pytest.mark.parametrize("provider,explicit", [
    ("claude", ("claude-opus-5-5", "high")),
    ("codex", ("gpt-6.2-sol", "high")),
    ("cursor", ("auto", "default")),
])
@pytest.mark.parametrize("use_defaults", [True, False])
def test_cli_schedule_insert(monkeypatch, tmp_path, provider, explicit, use_defaults):
    flags = {} if use_defaults else dict(zip(("model", "effort"), explicit))
    payload = cli_schedule_payload(monkeypatch, tmp_path, provider, **flags)
    expected = catalog()["profiles"]["desktop_manual"][provider] if use_defaults else explicit
    assert (payload["model"], payload["effort"]) == tuple(expected)
    assert (payload["requested_model"], payload["requested_effort"]) == (
        flags.get("model"), flags.get("effort"))

    async def run():
        store, _, _, _, surface, message = await fixture(tmp_path)
        try:
            reply = await surface.schedule_insert(message("schedule.insert", **payload))
            assert reply["type"] == "schedule.insert.ok"
            row = await surface._schedule_target(reply["schedule"]["schedule_id"])
            assert row["resolved_provider"] == provider
            assert (row["resolved_model"], row["resolved_effort"]) == tuple(expected)
            assert (row["requested_model"], row["requested_effort"]) == (
                flags.get("model", ""), flags.get("effort", ""))
        finally:
            store.stop()

    asyncio.run(run())


def test_cli_schedule_rejects_incorrect_profile_default(monkeypatch, tmp_path):
    payload = cli_schedule_payload(monkeypatch, tmp_path, "codex")
    payload.update(model="gpt-6.2-sol", effort="high")

    async def run():
        store, _, _, _, surface, message = await fixture(tmp_path)
        try:
            with pytest.raises(VerbError) as refused:
                await surface.schedule_insert(message("schedule.insert", **payload))
            assert refused.value.code == "spawn_request_invalid"
        finally:
            store.stop()

    asyncio.run(run())


def test_cli_schedule_fires_resolved_defaults_once(monkeypatch, tmp_path):
    payload = cli_schedule_payload(monkeypatch, tmp_path, "codex")
    assert payload["requested_model"] is None and payload["requested_effort"] is None

    async def run():
        store, _, pane, ctl, surface, message = await fixture(tmp_path, launch_alias="primary")
        try:
            saved = await surface.schedule_insert(message("schedule.insert", **payload))
            sid = saved["schedule"]["schedule_id"]
            row = await surface._schedule_target(sid)
            chosen = (row["resolved_provider"], row["resolved_model"], row["resolved_effort"])
            assert chosen == ("codex", *catalog()["profiles"]["desktop_manual"]["codex"])
            dispatched = []
            spawn = ctl.spawn

            async def capture(msg, host):
                dispatched.append((msg["provider"], msg["model"], msg["effort"]))
                return await spawn(msg, host)

            monkeypatch.setattr(ctl, "spawn", capture)
            request = message("schedule.run", schedule_id=sid)
            fired = await surface.schedule_run(dict(request))
            assert fired["schedule"]["state"] == "fired"
            assert await surface.schedule_run(dict(request)) == fired
            assert dispatched == [chosen] and pane.launches == 1
        finally:
            await asyncio.gather(*tuple(ctl._background_spawns), return_exceptions=True)
            store.stop()

    asyncio.run(run())
