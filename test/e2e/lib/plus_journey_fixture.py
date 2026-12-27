"""Synthetic Plus entry for the isolated installed-client journey. No device, provider or production input."""
import json
from pathlib import Path
from datetime import datetime, timezone

import thread_chat
import thread_tags as tags

OPERATOR = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
TITLE = "Pentacle sprint retrospective"
LANE, LANE_TITLE = "wl-plus-journey", "Plus journey lane"
FIRST = ("First user input", "First response")


class PlusJourney:
    """Stand in for the provider at the spawn boundary only; binding, naming and filing are real."""

    def __init__(self, server, ledger, scratch):
        self.server, self.ledger, self.store = server, ledger, ledger.store
        path = self.store._path
        # Only an in-memory test store or the gate's own scratch database.
        if path != ":memory:" and not Path(path).resolve().is_relative_to(Path(scratch).resolve()):
            raise ValueError("requires isolated fixture")
        self.host = ledger.composite_stream.split(":")[0]

    def operator(self):
        """A real operator credential from the gate's own registry, as the Plus button sends."""
        credential, _ = self.server.operator_credential_registry.issue("pentacle", label="plus journey fixture")
        principal = "operator:" + credential
        return dict(operator_authenticated=True, operator_principal=principal, current_operator=lambda: principal,
                    credential_id=credential, transport="v2", operator_trusted=True, connection_client="pentacle")

    async def chat(self, name):
        """The real Plus spawn RPC. Only the provider launch is the fixture's ready seat."""
        import thread_chat
        session = await self.store.open_session(self.host, name, visibility="default", provider="codex",
                                                role="worker", pane_status="pane_alive")
        await self.server.sessions.refresh()
        sid = f"{self.host}:{name}"
        ready = dict(session, stream_id=sid, status="open", bootstrap_state="ready")
        original = self.server._on_spawn

        async def launched(msg):
            return {"type": "spawn.ok", "stream_id": sid, "state": "ready", "session": ready}
        self.server._on_spawn = launched
        try:
            choices = dict(host=self.host, provider="codex", model="fixture-codex", effort="low",
                           catalog_version="fixture", resolution_source="profile_default")
            return await thread_chat.spawn(self.ledger, dict(request_id="web-gate-plus-" + name, **choices),
                                           self.operator())
        finally:
            self.server._on_spawn = original

    async def ingest(self, stream, index, kind, text):
        from ingest import append_ingested_event
        event = {"stream_id": stream, "provider": "codex", "kind": kind, "text": text,
                 "timestamp": datetime.now(timezone.utc).isoformat(),
                 "raw": {"jsonl_record_uuid": f"{stream}-{index}", "jsonl_event_index": index}}
        await append_ingested_event(self.store, self.server.broadcast, event, recent_limit=500,
                                    sessions=self.server.sessions)

    async def run(self):
        for name, value in ((tags.KINDS, "goal,lane,management,idea,issue,general_question,thread"),
                            (tags.APPEND_V2, "on"), (tags.EVOLUTION, "off")):
            await self.ledger.request("setting.set", dict(name=name, value=value), OPERATOR)

        # This filing target has no work of its own. Keep it open through
        # inventory reconciliation, reconnect and reload.
        def lane(conn):
            with conn:
                conn.execute("""INSERT OR IGNORE INTO v2_assistant_composite_lanes
                    (lane_id,stream_id,phase,title,work_state,parked_at,parked_reason,created_at,updated_at)
                    VALUES (?,?,'execution',?,'paused','2026-01-01T00:00:00Z',
                            'Reserved for Plus filing','2026-01-01','2026-01-01')""",
                             (LANE, self.ledger.composite_stream, LANE_TITLE))
        await self.store.submit(lane)
        opened = await self.chat("web-gate-plus")
        identity, chat = opened["thread_id"], opened["chat"]
        lead = dict(token_verified=True, stream_id=chat["stream_id"], session_generation=chat["generation"])
        # The exact lead titles itself, the agent-orch title boundary, and learns its filing sequence.
        titled = await self.server._on_rename({"stream_id": chat["stream_id"], "display_name": TITLE,
                                               "_auth_context": lead})
        shown = await self.ledger.request("thread.show", dict(thread_id=identity, include_context=True), lead)
        choice, = [c for c in shown.get("lane_choices", []) if c["lane_id"] == LANE]
        await self.ledger.request("thread.file", dict(thread_id=identity, filing_mode="home_lane_v1", home_lane=LANE,
                                                      expected_filing=titled["thread"]["filing_sequence"]), lead)
        for index, (kind, text) in enumerate(zip(("USER", "ASSIST_TEXT"), FIRST)):
            await self.ingest(chat["stream_id"], index, kind, text)
        # Negative control: an untitled, unfiled Plus Chat must fail every Plus expectation.
        control = await self.chat("web-gate-plus-control")
        named, unnamed = [await self.ledger.request("thread.show", dict(thread_id=t, include_context=True), OPERATOR)
                          for t in (identity, control["thread_id"])]
        # Both expectations come from the actual registrations, not from the fixture's own constants.
        if named["title"] != TITLE or named["filing"]["home_lane"] != LANE:
            raise AssertionError("fixture did not name or file the Plus thread")
        if not thread_chat.placeholder(unnamed["title"]) or unnamed["filing"]["home_lane"] is not None:
            raise AssertionError("control is not an unnamed, unfiled Plus thread")
        return dict(entry="plus", thread=identity, stream=chat["stream_id"], title=named["title"],
                    lane=named["filing"]["home_lane"], lane_title=choice["title"], user=[FIRST[0]], assistant=[FIRST[1]],
                    control=dict(thread=control["thread_id"], stream=control["chat"]["stream_id"],
                                 title=unnamed["title"]))


def write_state(scratch, state):
    scratch.joinpath(state["entry"] + "-journey-state.json").write_text(json.dumps(state))
