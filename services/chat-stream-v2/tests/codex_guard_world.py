"""A service with a front desk, a lead and one Codex agent that writes a real transcript file."""

import asyncio
from datetime import UTC, datetime
import json

import codex_guard
from codex_guard import CodexGuard
from ledger import Ledger
from main import assemble_sessions
from store import Store
import tmux_transport

HOST, PEER = "fixture", "peer"
AGENT, DESK, LEAD = f"{HOST}:agent", f"{HOST}:desk", f"{HOST}:lead"
NATIVE = "00000000-0000-4000-8000-000000000001"


def now():
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def turn(model, effort="high"):
    return {"type": "turn_context", "timestamp": now(), "payload": {"turn_id": "t", "model": model, "effort": effort}}


def settings(model, effort):
    return {"type": "event_msg", "timestamp": now(), "payload": {
        "type": "thread_settings_applied", "thread_id": NATIVE,
        "thread_settings": {"model": model, "reasoning_effort": effort}}}


def refusal(code):
    return {"type": "event_msg", "timestamp": now(), "payload": {
        "type": "task_complete", "turn_id": "refused", "error": {"message": "private", "codex_error_info": code}}}


def message(number):
    return {"type": "response_item", "timestamp": now(), "ordinal": number, "payload": {
        "type": "message", "role": "assistant", "id": f"m{number}",
        "content": [{"type": "output_text", "text": f"answer {number}"}]}}


class Terminal(tmux_transport.Tmux):
    """The real transport down to its last step. `on` runs when that tmux command is reached."""

    def __init__(self, world, host=HOST, **on):
        super().__init__(host=host, agents=world.store.agents)
        self.commands, self.on = [], on

    async def _run(self, *args, stdin=None, timeout=10.0):
        self.commands.append(args)
        if hook := self.on.get(args[0].replace("-", "_")):
            await hook()
        if args[0] == "capture-pane":
            return 0, "› Ask Codex to do anything\n\n  gpt-6.3-astra high · ~/project"
        if args[0] == "has-session":
            return 1, "can't find session"
        return 0, "0 %1" if args[0] == "display-message" else ""

    @property
    def effects(self):
        return [args[0] if args[0] != "send-keys" else args[-1] for args in self.commands
                if args[0] in ("paste-buffer", "send-keys", "new-session")]


class World:
    def __init__(self, tmp_path, host=HOST):
        self.path, self.tmp, self.agent_host = str(tmp_path / "service.db"), tmp_path, host
        self.agent = f"{host}:agent"
        self.transcript = tmp_path / "rollout.jsonl"
        self.raw(json.dumps({"type": "session_meta", "timestamp": now(), "payload": {"id": NATIVE}}) + "\n")

    async def start(self):
        self.store = Store(self.path)
        self.store.start()
        self.sessions = assemble_sessions(self.store, local_host=HOST)
        self.ledger = Ledger(self.store, self.sessions)
        self.guard = self.store.agents.guard = CodexGuard(self.store, self.sessions, local_host=HOST)
        desk = await self.store.fetch_session(HOST, "desk")
        if desk:
            self.bind(desk)
        return self

    def bind(self, desk):
        self.store.lifecycle_front_desk = {"name": "primary", "env_binding": {
            "stream_id": DESK, "generation": desk["session_generation"]}}

    async def seat(self, name, host=HOST, **fields):
        return await self.sessions.open(host, name, pane_status="pane_alive", **{"provider": "claude", **fields})

    async def codex(self, name="agent", **fields):
        return await self.seat(name, self.agent_host, **{
            "provider": "codex", "requested_model": "gpt-6.3-astra", "requested_effort": "high",
            "effective_model": "gpt-6.3-astra", "effective_effort": "high", "parent_stream_id": LEAD, "pane_pid": "42",
            **({"jsonl_path": str(self.transcript)} if self.agent_host == HOST else {}), **fields})

    async def restart(self):
        await asyncio.gather(*self.guard._tasks, return_exceptions=True)
        self.store.stop()
        return await self.start()

    def raw(self, text, path=None):
        with open(path or self.transcript, "a") as handle:
            handle.write(text)

    def write(self, *records, path=None):
        self.raw("".join(json.dumps(record) + "\n" for record in records), path)

    def stop(self, stream_id=None):
        return self.store.agents.stop(stream_id or self.agent)

    async def sql(self, statement, *values):
        def run(conn):
            rows = [tuple(row) for row in conn.execute(statement, values)]
            conn.commit()
            return rows
        return await self.store.submit(run)

    async def told(self):
        return dict(await self.sql("SELECT recipient_stream_id, count(*) FROM v2_outbound_notices "
                                   "WHERE kind='agent_stop' GROUP BY 1"))

    async def auth(self, stream_id):
        row = await self.store.fetch_session(*stream_id.split(":"))
        return {"token_verified": True, "stream_id": stream_id, "session_generation": row["session_generation"]}

    async def report(self, report_id="r1", stream_id=None, **fields):
        stream_id = stream_id or self.agent
        return await self.ledger.report({
            "type": "report", "report_id": report_id, "from_stream_id": stream_id, "msg_id": 0, "status": "done",
            "summary": "The commissioned step is finished.", "no_findings": True, "findings": [], "next_action": "Nothing is left to do.", "stream_token": "credential", "_auth_context": await self.auth(stream_id), **fields})

    async def reports(self):
        return [row[0] for row in await self.sql("SELECT report_id FROM v2_reports")]


def play(tmp_path, scenario, *, host=HOST, **agent):
    async def run():
        world = await World(tmp_path, host).start()
        try:
            world.guard._began -= codex_guard.START_S  # The service has been running for a while.
            world.bind(await world.seat("desk"))
            await world.seat("lead")
            await world.codex(**agent)
            await scenario(world)
        finally:
            await asyncio.gather(*world.guard._tasks, return_exceptions=True)
            world.store.stop()
    asyncio.run(run())
