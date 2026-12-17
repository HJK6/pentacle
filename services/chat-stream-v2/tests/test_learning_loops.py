"""Through the daemon desk gate, real temporary composite chat, real Git and native ledger tables."""
import asyncio
from copy import deepcopy
from datetime import datetime
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import learning_config as config
import learning_loops as loops
import learning_scheduler as scheduler
from guidance_world import guidance_world
from test_retro_guidance_rpc import run, call, auth, note, ASSISTANT, ROOT, OTHER

MODEL = "test-reviewer"
ZONE = "America/Chicago"


class Desk:
    def __init__(self, h, repo):
        self.h = h
        self.repo = repo
        self.host = dict(stream=ASSISTANT, operator="operator:fixture", repository=str(repo.path), models=[MODEL])
        self.h.retro.learning = self.host
        self.memory, self.activity = config.examples(repo.base, 1, ZONE, MODEL)
        self.third = dict(self.memory, id="third", groups={"scan": dict(self.memory["groups"]["inventory"],
                            schedule={"kind": "interval", "seconds": 60})})
        self.n = 0
        self.fleet = SimpleNamespace(current_desk=lambda c: (ROOT, h.generation))

    async def rpc(self, verb, who=None, **args):
        return (await call(self.h, "assistant.learning.manage", dict(action=verb, args=args), who))["result"]

    async def publish(self, message, request_id=None):
        self.n += 1
        key = request_id or f"result-{self.n}"
        msg = note(self.h, key, ref="message:first")
        msg["message"] = message
        await self.h.composite.publish(msg, actor_stream_id=ROOT)
        return "publication:" + key

    async def reply(self, target, message, principal="operator:fixture"):
        self.n += 1
        identity = f"reply-{self.n}"
        await self.h.composite.accept_input(dict(message=message, msg_id=identity, request_id=identity,
                                                reply_to_message_id=target), operator_principal=principal)
        return identity

    async def stage(self, action, ident, **params):
        current = next((r for r in await self.rpc("list") if r["id"] == ident), dict(revision=0, generation=0))
        if action in ("enable", "cutover"):
            params.setdefault("safety", [])
        return await self.rpc("stage", **dict(params, action=action, id=ident, revision=current["revision"],
                                               generation=current["generation"]))

    async def consent(self, pending):
        message = await self.publish(pending["shown"], pending["request_id"])
        ticket = pending["ticket"]
        return dict(message=message, ticket=ticket, input=await self.reply(message, "approve " + ticket))

    async def change(self, action, ident, **params):
        pending = await self.stage(action, ident, **params)
        return await self.rpc("apply", **await self.consent(pending))

    async def tick(self, now):
        await scheduler.tick(self.h.retro, self.fleet, now)

    async def db(self, fn):
        def work(c):
            with loops.txn(c):
                return fn(c)
        return await self.h.store.submit(work)

    async def seat(self, name="worker"):
        seat = await self.h.store.open_session("fixture-root", name, provider="codex", pane_pid="1212")
        await self.db(lambda c: c.execute("UPDATE sessions SET effective_model=?,effective_effort='high' WHERE session_name=?",
                                         (MODEL, name)).rowcount)
        return dict(seat="fixture-root:" + name, seat_generation=seat["session_generation"])

    async def reserve(self, run_id, seat, **opts):
        data = await self.rpc("packet", run=run_id)
        arg = dict(run=run_id, generation=data["generation"], kind="review", grant="test-grant", shared=False, **seat)
        return await self.rpc("reserve", **(arg | opts))

    async def finish(self, reserved, **opts):
        attempt = reserved["attempt"]
        await self.rpc("confirm", attempt=attempt, receipt="send-" + attempt[:12])
        ids = list(reserved["packet"]["items"])
        args = dict(attempt=attempt, state="reviewed", records=[], sources=ids, covered=ids, proposals=[], reason="")
        return await self.rpc("finish", **(args | opts))


def journey(tmp_path, monkeypatch, body):
    repo = guidance_world(tmp_path, monkeypatch)
    async def go(store, h):
        await h.route("first")
        desk = Desk(h, repo)
        await h.retro.initialize()
        await body(desk)
    run(tmp_path, go)


def test_consent_and_third_loop(tmp_path, monkeypatch):
    async def check(d):
        cfg = d.third
        with pytest.raises(ValueError, match="actor_generation_unverified"):
            await d.rpc("list", auth(d.h, OTHER))
        with pytest.raises(ValueError, match="learning_source"):
            await d.rpc("validate", config=dict(cfg, groups={"bad": dict(cfg["groups"]["scan"], source="shell")}))
        row = await d.change("add", "third", config=cfg)
        assert row["state"] == "paused"
        staged = await d.stage("enable", "third", safety=["duplicate"])
        wrong = await d.publish(staged["shown"].replace("inventory", "other"))
        with pytest.raises(ValueError, match="unresolved"):
            await d.reply(wrong, "approve " + staged["ticket"])
        with pytest.raises(ValueError, match="not_shown"):
            await d.rpc("apply", ticket=staged["ticket"], message=wrong,
                        input="copied-ticket")
        copied = await d.publish(staged["shown"])
        with pytest.raises(ValueError, match="unresolved"):
            await d.reply(copied, "approve " + staged["ticket"])
        with pytest.raises(ValueError, match="not_shown"):
            await d.rpc("apply", ticket=staged["ticket"], message=copied, input="first")
        # New ticket after a copied publication. Strict chat also prevents repeating the same prose.
        staged = await d.stage("enable", "third", safety=["duplicate"])
        authz = await d.consent(staged)
        bare = authz["message"].removeprefix("publication:")
        await d.h.route(bare)
        collision = await d.reply(bare, "approve " + staged["ticket"])
        with pytest.raises(ValueError, match="consent"):
            await d.rpc("apply", **(authz | dict(input=collision)))
        await d.reply(authz["message"], "withdraw")
        with pytest.raises(ValueError, match="consent"):
            await d.rpc("apply", **authz)
        authz["input"] = await d.reply(authz["message"], "approve " + staged["ticket"])
        row = await d.rpc("apply", **authz)
        with pytest.raises(ValueError, match="spent"):
            await d.rpc("apply", **authz)
        assert (await d.rpc("receipt", ticket=staged["ticket"]))["receipt"] == authz["input"]
        stat = await d.rpc("status", id="third")
        due = stat["groups"][0]["due"]
        await d.tick(due + 500)
        status = await d.rpc("status", id="third")
        assert status["groups"][0]["due"] == due + 540
        rid = status["recent"][0]["run"]
        old = await d.rpc("packet", run=rid)
        assert old["items"]
        edited = deepcopy(cfg)
        edited["groups"]["scan"]["schedule"]["seconds"] = 21 * 86400
        edited["prompt"] = "Check duplicate sections."
        change = await d.stage("edit", "third", config=edited)
        shown = await d.publish(change["shown"], change["request_id"])
        with pytest.raises(ValueError, match="approval_missing"):
            await d.rpc("apply", ticket=change["ticket"], message=shown, input="made-up")
        stale = await d.consent(await d.stage("disable", "third"))
        await d.rpc("apply", ticket=change["ticket"], message=shown, input=await d.reply(shown, "approve " + change["ticket"]))
        assert (await d.rpc("packet", run=rid))["config"] == cfg
        with pytest.raises(ValueError, match="stale"):
            await d.rpc("apply", **stale)
        await d.change("disable", "third")
        await d.tick(due + 99999999)
        assert len((await d.rpc("status", id="third"))["recent"]) == 1
        await d.change("enable", "third", safety=["duplicate"])
        assert (await d.rpc("incident", id="third", reason="duplicate"))["state"] == "paused"
        await d.change("release", "third")
        await d.change("enable", "third")
        await d.tick(due + 99999999)
        assert len((await d.rpc("status", id="third"))["recent"]) == 2
        await d.change("disable", "third")
        await d.change("retire", "third")
        assert len((await d.rpc("history", id="third"))["revisions"]) == 2
        with pytest.raises(ValueError):
            await d.change("add", "third", config=cfg)
    journey(tmp_path, monkeypatch, check)


def test_receipt_syntax_does_not_classify_an_opaque_send_id_as_a_phone_number():
    assert config.reference("send-123456789012") == "send-123456789012"
    with pytest.raises(ValueError):
        config.reference("token=not-an-id")


def test_calendar_gap_fold_and_month_end():
    tz = ZoneInfo(ZONE)
    def check(schedule, since, expected):
        start = datetime.fromisoformat(since).replace(tzinfo=tz).timestamp()
        assert datetime.fromtimestamp(config.next_due(dict(schedule, zone=ZONE), start), tz).isoformat() == expected
    check(dict(kind="daily", time="02:30"), "2026-03-08", "2026-03-08T03:00:00-05:00")
    check(dict(kind="weekly", time="01:30", day=7), "2026-11-01", "2026-11-01T01:30:00-05:00")
    check(dict(kind="daily", time="01:30"), "2026-11-01T01:31", "2026-11-02T01:30:00-06:00")
    check(dict(kind="monthly", time="10:15", day=31), "2026-02-01", "2026-02-28T10:15:00-06:00")


def test_private_settings_require_digest_and_owner_only_file(tmp_path, monkeypatch):
    path = tmp_path / "policy"
    path.write_text(json.dumps(dict(stream=ASSISTANT, operator="operator:fixture", repository=str(tmp_path),
                                    models=[MODEL])))
    monkeypatch.setenv("PENTACLE_LEARNING_CONFIG", str(path))
    monkeypatch.setenv("PENTACLE_LEARNING_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    path.chmod(0o644)
    assert config.policy() is None
    path.chmod(0o600)
    assert config.policy()
    path.write_text(path.read_text().replace("fixture", "other"))
    assert config.policy() is None


def test_queued_pause_resume_handoff_and_expired_attempt(tmp_path, monkeypatch):
    from outbound_notices import OutboundNoticeQueue
    from test_handoff_custody import Recorded

    async def check(d):
        transport = Recorded()
        queue = OutboundNoticeQueue(d.h.store, transport)
        d.h.retro.attach(queue, d.fleet)
        await d.change("add", "third", config=d.third)
        await d.change("enable", "third")
        due = (await d.rpc("status", id="third"))["groups"][0]["due"]
        await d.tick(due)
        before = await d.rpc("status", id="third")
        rid = before["recent"][0]["run"]
        await d.change("disable", "third")
        await queue.drain_once(kinds={"learning_due"}, force=True)
        assert transport.pasted == []
        await d.change("enable", "third")
        await d.tick(due + 1)
        await d.tick(due + 2)
        for _ in range(2):
            await queue.drain_once(kinds={"learning_due"}, force=True)
        assert len(transport.pasted) == 1 and transport.pasted[0][1] == ROOT
        worker = await d.seat()
        a = await d.reserve(rid, worker)
        await d.change("disable", "third")
        with pytest.raises(ValueError, match="paused_or_stale"):
            await d.reserve(rid, worker)
        successor = await d.h.store.open_session("peer", "replacement", provider="codex", pane_pid="2121")
        generation = successor["session_generation"]
        await d.db(lambda c: c.execute("INSERT OR REPLACE INTO v2_assistant_direct_binding VALUES(?,?,?,?,?)",
                       (d.h.composite.config.name, "peer:replacement", generation, 1, "2030-01-01T00:00:00Z")).rowcount)
        with pytest.raises(ValueError, match="unauthorized"):
            await d.rpc("status", id="third")
        new = auth(d.h, "peer:replacement", generation)
        ack = await d.rpc("confirm", new, attempt=a["attempt"], receipt="recovered-send")
        assert ack["reconciliation_only"]
        ids = list(a["packet"]["items"])
        await d.rpc("finish", new, attempt=a["attempt"], state="reviewed", sources=ids, covered=ids,
                    proposals=[], records=[], reason="")
        final = await d.rpc("status", new, id="third")
        assert final["coverage"]["backlog"] == 0 and final["usage"]["incomplete"]
    journey(tmp_path, monkeypatch, check)


def test_fair_tick_error_isolation_and_empty_scan(tmp_path, monkeypatch):
    async def check(d):
        for ident in ("alpha", "beta", "gamma"):
            await d.change("add", ident, config=dict(d.third, id=ident))
            await d.change("enable", ident)
        due = max(r[0] for r in await d.db(lambda c: c.execute("SELECT due FROM learning_group").fetchall()))
        def fail(*_):
            raise ValueError("learning_history_missing")
        with monkeypatch.context() as patch:
            patch.setattr(scheduler, "scan", fail)
            await d.tick(due)
        for i in range(2):
            await d.tick(due + i)
        assert (await d.rpc("status", id="alpha"))["fault"]
        assert all([bool((await d.rpc("status", id=k))["recent"]) for k in ("beta", "gamma")])
        await d.tick(due + 301)
        assert not (await d.rpc("status", id="alpha"))["fault"]
        await d.change("add", "empty", config=dict(d.third, id="empty",
                       groups={"docs": dict(d.third["groups"]["scan"], filters=["work"])}))
        await d.change("enable", "empty")
        await d.tick(due + 600)
        empty = await d.rpc("status", id="empty")
        assert empty["recent"][0]["state"] == "empty" and empty["usage"]["total_tokens"] == 0
    journey(tmp_path, monkeypatch, check)


def test_cli_wire_to_bound_daemon_and_direct_denial(tmp_path, monkeypatch):
    """Use the real parser and client allowlist, substituting only the local loopback transport."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "agent-orch"))
    from agent_orch import cli, wsclient
    from agent_orch.config import Config

    async def check(d):
        h = d.h
        h.retro.server._composite_for_message = lambda msg: h.composite
        cfg = Config("ws://127.0.0.1:1", "fixture", "fixture", tmp_path)
        monkeypatch.setattr(cli, "load_config", lambda: cfg)
        monkeypatch.setenv("AGENT_ORCH_STREAM_ID", ROOT)
        monkeypatch.setenv("AGENT_ORCH_STREAM_TOKEN", "fixture")
        replies = []
        event_loop = asyncio.get_running_loop()
        async def transport(config, payload, **kw):
            msg = dict(payload, _auth_context=auth(h))
            answer = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(h.retro.handle(msg), event_loop))
            replies.append(answer)
            return answer
        monkeypatch.setattr(wsclient, "_one_shot_rpc", transport)
        async def command(verb, params):
            path = tmp_path / "local.json"
            path.write_text(json.dumps(params))
            parsed = cli.build_parser().parse_args(["assistant", "learning", verb, "--data-file", str(path)])
            return await asyncio.to_thread(parsed.func, parsed)
        assert await command("stage", dict(action="add", id="third", revision=0, generation=0, config=d.third)) == 0
        pending = replies[-1]["result"]
        shown = await d.publish(pending["shown"], pending["request_id"])
        forged = dict(message=shown, ticket=pending["ticket"], input="first")
        assert await command("apply", forged) != 0
        assert not await d.rpc("list")
        forged["input"] = await d.reply(shown, "approve " + pending["ticket"])
        assert await command("apply", forged) == 0
        assert replies[-1]["result"]["state"] == "paused"
        with pytest.raises(ValueError, match="spent"):
            await d.rpc("apply", **forged)
    journey(tmp_path, monkeypatch, check)


def test_unprovisioned_daemon_exposes_only_inactive_readback(tmp_path, monkeypatch):
    monkeypatch.delenv("PENTACLE_LEARNING_CONFIG", raising=False)
    async def check(store, h):
        verb = "assistant.learning.manage"
        assert await call(h, verb, dict(action="list")) == dict(inactive=True, result=[])
        with pytest.raises(ValueError, match="inactive"):
            await call(h, verb, dict(action="stage", args={}))
        assert not await h.retro.read(lambda c: c.execute("SELECT 1 FROM learning_loop").fetchall())
    run(tmp_path, check)
