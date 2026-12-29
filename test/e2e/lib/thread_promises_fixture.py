"""Synthetic check-ins for the isolated installed-client journey. No device or production input."""
import asyncio
import json
import os
import time

import assistant_owed
import thread_promises
import thread_tags as tags

OPERATOR = {"operator_authenticated": True, "operator_principal": "operator:fixture"}


DENIALS = ("events", "timeline", "show", "list", "overview", "home_history", "home_checkins", "thread_checkins")
LANE = "wl-promises"
PRIVATE = "Fixture home "


def inventory(rows, own, title, home):
    ids = [r["thread_id"] for r in rows]
    assert ids == [own] and rows[0]["title"] == title
    text = json.dumps(rows)
    assert all(word not in text for word in (home, PRIVATE, "proof-home-"))
    return dict(ids=ids, count=len(ids), title=title, preview=rows[0].get("preview") or "")


def verify_read(state, verb, request, reply):
    """Check the actual isolated client's authorized response, not just a request count."""
    assert not reply.get("error_code")
    thread = state["thread"]
    if verb == "checkins":
        kind = "home" if request.get("home_stream_id") else "thread"
        if kind == "home":
            assert request["home_stream_id"] == state["stream"]
        else:
            assert request["thread_id"] == thread
        receipt = state["receipts"][kind]
        assert reply["checkins"] == ([] if state["phase"] == "final" else [dict(
            publication_key=receipt["publication_key"], due_at=receipt["when"], overdue=state["phase"] == "due")])
        return kind
    text = json.dumps(reply)
    assert all(word not in text for word in (state["protected"], PRIVATE, "proof-home-"))
    if verb == "thread.list":
        visible = inventory(reply["threads"], thread, state["title"], state["protected"])
        assert visible == state["inventory"]
        for key in ("count", "total"):
            assert reply.get(key, visible["count"]) == visible["count"]
        return "list"
    if verb == "thread.show":
        assert request["thread_id"] == reply["thread_id"] == thread
        return "show"
    assert verb == "timeline" and request["thread"] == thread
    for receipt in state["history"]["thread"]:
        row, = [r for r in reply["entries"] if r["subject_kind"] == "publication"
                and r["subject_stream"] == "thread:" + thread and r["subject_id"] == receipt["publication_key"]]
        assert not row["source_missing"] and row["full_text"] and receipt["message"] in row["text"]
    return "timeline"


def observe_reads(server, scratch):
    """Record only validated fixture responses and anonymous connection numbers."""
    original_context, original_dispatch = server._auth_context, server._dispatch
    connections = {}
    verbs = {"thread_ledger." + name: name for name in ("thread.list", "thread.show", "timeline")}
    verbs["assistant.owed.checkins"] = "checkins"

    async def context(self, websocket, msg):
        auth = await original_context(self, websocket, msg)
        if (msg.get("type") in verbs and auth.get("operator_authenticated")
                and not auth.get("scoped_principal") and not auth.get("scope")):
            connections.setdefault(websocket, (len(connections) + 1, auth.get("connection_client")))
        return auth

    async def dispatch(self, raw, *, websocket=None):
        response = await original_dispatch(self, raw, websocket=websocket)
        state_path = scratch / "promise-state.json"
        if websocket not in connections or not state_path.exists():
            return response
        try:
            request = json.loads(raw)
        except (ValueError, TypeError):
            return response
        if not isinstance(request, dict) or request.get("type") not in verbs:
            return response
        epoch, client = connections[websocket]
        state = json.loads(state_path.read_text())
        verb = verbs[request["type"]]
        sample = dict(epoch=epoch, client=client, kind=verb, phase=state["phase"], valid=False)
        try:
            frame, = [r for r in response if r["request_id"] == request["request_id"]]
            assert frame["type"] == request["type"] + ".ok"
            sample.update(kind=verify_read(state, verb, request, frame), valid=True)
        except (AssertionError, ValueError, TypeError, KeyError) as error:
            sample["failure"] = type(error).__name__
        with (scratch / "promise-reads.jsonl").open("a") as record:
            print(json.dumps(sample), file=record)
        return response

    server._auth_context, server._dispatch = context, dispatch


def refusal(reply):
    assert reply.get("error_code") == "scope_denied"
    assert set(reply) - {"error"} == {"type", "request_id", "error_code"}
    if "error" in reply:
        assert reply["error"] == "scoped credential may read only its own stream"
    return reply["error_code"]


async def denied_clients(server, registry_path, stream, thread, home):
    """Real restricted clients on the disposable listener. Retain only refusal codes."""
    from _shared import operator_auth
    from websockets.asyncio.client import connect

    registry = server.operator_credential_registry
    if registry.path != registry_path or not thread:
        raise ValueError("isolated registry required")
    results = {}
    for kind in ("pentacle", "pentacle-mobile"):
        _, credential = registry.issue(kind, scope={"stream": "local:web-gate-seam"})
        identity = operator_auth.decode_envelope(credential)
        async with asyncio.timeout(10), connect(f"ws://127.0.0.1:{server.port}") as client:
            hello = json.loads(await client.recv())
            auth = dict(scheme=operator_auth.AUTH_SCHEME, credential_id=identity["credential_id"],
                        proof=operator_auth.make_proof(identity["proof_key"], hello["auth"]["operator"]["nonce"],
                                                       identity["credential_id"], kind))
            await client.send(json.dumps(dict(type="hello", client=kind, auth_v2=auth,
                                             subscribe=dict(mode="rpc", snapshot=False))))
            async def read():
                raw = await client.recv()
                if any(s in raw for s in (PRIVATE, "Fixture thread ", "proof-home-", "proof-thread-", home, thread)):
                    raise AssertionError("private fixture material exposed")
                return json.loads(raw)

            assert (await read())["type"] == "hello"
            snapshot = await read()
            assert snapshot["type"] == "snapshot" and not snapshot["sessions"]
            codes = {}
            for label, command, args in (
                    ("ping", "ping", {}),
                    ("events", "request_stream_events", dict(stream_id=stream)),
                    ("timeline", "thread_ledger.timeline", dict(thread=thread, full=True)),
                    ("show", "thread_ledger.thread.show", dict(thread_id=thread, include_context=True)),
                    ("list", "thread_ledger.thread.list", {}),
                    ("overview", "thread_ledger.thread.list", dict(overview=True, include_context=True)),
                    ("home_history", "thread_ledger.assistant.home.history", dict(thread_id=home)),
                    ("home_checkins", "assistant.owed.checkins", dict(home_stream_id=stream)),
                    ("thread_checkins", "assistant.owed.checkins", dict(thread_id=thread))):
                key = "control-" + label
                await client.send(json.dumps(dict(type=command, request_id=key, **args)))
                while (reply := await read()).get("request_id") != key:
                    pass
                if label == "ping":
                    assert not reply.get("error_code")
                    codes[label] = "connected"
                else:
                    assert reply["type"] == command + ".error"
                    codes[label] = refusal(reply)
            assert set(codes) == {"ping", *DENIALS}
            results[kind] = codes
    return results


class PromiseJourney:
    def __init__(self, composite):
        self.composite = composite
        self.stream = composite.config.stream_id
        if self.stream not in {"local:web-gate-assistant", "fixture-chat:assistant"}:
            raise ValueError("requires isolated fixture")
        self.ledger = composite.thread_ledger
        self.receipts = {}
        self.history = {"thread": [], "home": []}
        self.handoff = None

    async def assign(self, name):
        host = self.stream.split(":")[0]
        seat = await self.composite.store.open_session(host, name, visibility="visible", provider="codex",
                                                       role="worker", pane_status="pane_alive")
        self.lead = dict(token_verified=True, stream_id=host + ":" + name,
                         session_generation=seat["session_generation"])
        return await self.ledger.request("thread.lead.set", dict(thread_id=self.thread, stream=self.lead["stream_id"]), self.desk)

    async def prepare(self):
        if thread_promises.enabled():
            raise ValueError("fixture requires a fresh database and disabled promise writer")
        for name, value in ((tags.KINDS, "goal,lane,management,idea,issue,general_question,thread"),
                            (tags.LEAD_PUBLISH_MODE, "reply"),
                            (tags.APPEND_V2, "on"), (tags.LEGACY_CUTOFF, "on"), (tags.PROTECTED_HOME, "on")):
            await self.ledger.request("setting.set", dict(name=name, value=value), OPERATOR)
        await self.composite.accept_input(dict(message="Fixture request", msg_id="promise-request",
                                               request_id="promise-request", thread_home_v2=True),
                                          operator_principal="operator:fixture",
                                          operator_admission=lambda: "operator:fixture")
        route = await self.composite.store.get_assistant_composite_route(stream_id=self.stream,
                                                                         input_identity="promise-request")
        self.home = json.loads(route["route_json"])["home_thread_id"]
        desk = await self.composite.binding()
        self.desk = dict(token_verified=True, stream_id=desk["stream_id"], session_generation=desk["generation"])
        args = dict(home_thread_id=self.home)
        preview = await self.composite.owed.request("reconcile", args, self.desk)
        if preview["open"] or preview["blocked"]:
            raise ValueError("expected empty fixture")
        await self.composite.owed.request("reconcile", dict(args, apply_digest=preview["digest"]), self.desk)
        self.title = await self.composite.store.read_feature(lambda c: c.execute(
            "SELECT title FROM v2_thread_events WHERE thread_id=? AND operation='opened'", (self.home,)).fetchone()[0])
        self.thread = (await self.ledger.request("thread.open", {"title": self.title}, self.desk))["thread_id"]
        def lane(conn):
            with conn:
                conn.execute("""INSERT INTO v2_assistant_composite_lanes
                    (lane_id,stream_id,phase,title,work_state,created_at,updated_at)
                    VALUES (?,?,'execution','Synthetic work','active','2026-01-01','2026-01-01')""", (LANE, self.stream))
        await self.composite.store.submit(lane)
        await self.ledger.request("thread.file", dict(thread_id=self.thread, home_lane=LANE, expected_filing=0), self.desk)
        await self.assign("promise-first")

    async def publish(self, kind, phase):
        key = "proof-" + kind + "-" + phase
        text = {"open": "link will follow", "delay": "waiting for build", "final": "link delivered"}[phase]
        message = "Fixture " + kind + " " + text
        previous = self.receipts.get(kind, {})
        if phase == "open":
            flags = dict(owes="Link", owes_due="+1h")
        elif phase == "delay":
            flags = dict(updates=previous["owed_id"], expected_revision=1, owes_due="+3h")
        else:
            flags = dict(closes=[previous["owed_id"]], expected_revision=2)

        async def send():
            if kind == "thread":
                return await self.ledger.request("thread.post", dict(thread_id=self.thread, key=key,
                                                  message=message, **flags), self.lead)
            request = dict(type="assistant.publish", request_id=key, composite_stream_id=self.stream,
                           publish_kind="prose", note_type="result", message=message, tags=["thread:" + self.home],
                           ref="message:promise-request" if phase == "open" else "owed:" + previous["owed_id"],
                           _auth_context=self.desk, **flags)
            return await self.composite.publish(request, actor_stream_id=self.desk["stream_id"])

        if kind == "home" and phase == "open":
            # Old-path compatibility. Seed one pre-handover promise in this
            # isolated store, then prove replay and settlement after upgrade.
            store = self.composite.store
            prior = await store.get(tags.HOME_ROUTE)
            try:
                await store.put(tags.HOME_ROUTE, "off")
                first = await send()
            finally:
                if prior is None:
                    def restore(conn):
                        with conn:
                            conn.execute("DELETE FROM kv WHERE k=?", (tags.HOME_ROUTE,))
                    await store.submit(restore)
                else:
                    await store.put(tags.HOME_ROUTE, prior)
        else:
            first = await send()
        repeat = await send()
        assert repeat["duplicate"] and repeat["event_id"] == first["event_id"]
        publication, = await self.composite.store.read_feature(lambda c: c.execute(
            """SELECT publication_key,created_at FROM v2_assistant_composite_publications
               WHERE event_id=? AND stream_id=?""",
            (first["event_id"], self.stream if kind == "home" else "thread:" + self.thread)).fetchall())
        self.receipts[kind] = dict(message=message, event_id=first["event_id"], **dict(publication),
                                  owed_id=first.get("owed_id") or previous["owed_id"], when=first.get("next_check_in"))
        self.history[kind].append(self.receipts[kind])

    async def deliver(self):
        """Exercise the real claim, final admission and delivery callback with isolated recipients."""
        import thread_promise_notices as notices
        from outbound_notices import OutboundNoticeQueue

        owner = self.composite.owed
        store = self.composite.store
        expected = {a["stream_id"]: a["session_generation"] for a in (self.desk, self.lead)}
        received = {}

        class Receiver:
            async def paste(self, target, body, *, before_body):
                await before_body()
                assert target not in received and "Promise overdue" in body
                received[target] = body

            async def deliver_outbound_notice(self, message, *, check_existing):
                target = message["to_stream_id"]
                assert not check_existing and expected[target] == message["_notification_answer_generation"]
                await notices.paste(store, message, self, target, message["message"])
                return {"delivery_status": "delivered"}

        def reserve(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                notices.due(conn, self.stream, owner.binding(conn), owner.stamp(), store, owner)
                # Only this fixture's force-claim can drain these rows.
                return conn.execute("""UPDATE v2_outbound_notices SET next_attempt_at=?
                    WHERE kind='owed_due' AND source_stream_id=? AND episode_id LIKE 'check-in:%'
                    AND delivered_at IS NULL RETURNING notice_id""", (time.time()+86400, self.stream)).fetchall()

        queue = OutboundNoticeQueue(store, Receiver())
        queue.owed.append(owner)
        queue.register_kind("owed_due", guard=owner.guard, on_delivered=owner.delivered)
        ids = await store.submit(reserve)
        assert len(ids) == 2
        for row in ids:
            assert await queue.deliver_now(row[0])
        assert received.keys() == expected.keys()
        for kind, target in (("home", self.desk), ("thread", self.lead)):
            assert self.receipts[kind]["owed_id"] in received[target["stream_id"]]
        previous = self.lead["stream_id"]
        assigned = await self.assign("promise-next")
        brief = await self.ledger.request("brief", dict(lane=LANE), self.lead)
        assert assigned["promises"] == brief["promises"]
        promise, = assigned["promises"]
        assert promise["overdue"] and promise["owed_id"] == self.receipts["thread"]["owed_id"]
        assert promise["revision"] == 1 and promise["due_at"] == self.receipts["thread"]["when"]
        assert all("Overdue" in row["text"] and promise["owed_id"] in row["text"] for row in (assigned, brief))
        host = self.stream.split(":")[0]
        replacement = await store.open_session(host, "promise-desk", visibility="default", role="assistant",
                                               provider="codex", pane_status="pane_alive")
        old = self.desk["stream_id"]
        new = await store.recover_assistant_binding(name=self.composite.config.name,
            target_stream_id=host + ":promise-desk", target_generation=replacement["session_generation"])
        self.desk = dict(token_verified=True, stream_id=new["stream_id"], session_generation=new["generation"])
        assert old != self.desk["stream_id"]
        from assistant_brief import Brief
        home = await Brief(store, self.composite, auth=self.desk).owed({}, owner.clock())
        assert self.receipts["home"]["owed_id"] in str(home) and "Overdue" in str(home)
        repeated = await store.submit(reserve)
        assert not repeated
        delivered = await store.read_feature(lambda c: c.execute("""SELECT count(*)
            FROM v2_assistant_owed WHERE stream_id=? AND due_notice_at IS NOT NULL""", (self.stream,)).fetchone()[0])
        assert delivered == 2
        self.handoff = dict(previous=previous, current=self.lead["stream_id"], repeated=len(repeated),
                            delivered=delivered, desk_replaced=True, brief_verified=True)

    async def advance(self, phase):
        if phase == "open":
            await self.prepare()
        if phase == "due":
            at = max(assistant_owed.instant(r["when"]).timestamp() for r in self.receipts.values())
            self.composite.owed.clock = lambda: at
            os.environ[thread_promises.SWITCH] = "1"
            try:
                await self.deliver()
            finally:
                os.environ.pop(thread_promises.SWITCH, None)
            view = await self.ledger.request("thread.show", {"thread_id": self.thread}, self.lead)
            assert view["promises"][0]["overdue"] and self.receipts["thread"]["owed_id"] in view["text"]
        else:
            self.composite.owed.clock = time.time
            os.environ[thread_promises.SWITCH] = "1"
            try:
                for kind in ("home", "thread"):
                    await self.publish(kind, phase)
            finally:
                os.environ.pop(thread_promises.SWITCH, None)
        for target in (dict(home_stream_id=self.stream), dict(thread_id=self.thread)):
            try:
                await self.composite.owed.request("checkins", target, self.lead)
            except ValueError:
                continue
            raise AssertionError("a seat read an operator projection")
        for options in ({}, dict(include_context=True, overview=True)):
            rows = (await self.ledger.request("thread.list", options, OPERATOR))["threads"]
            visible = inventory(rows, self.thread, self.title, self.home)
        route = await self.composite.store.get_assistant_composite_route(
            stream_id=self.stream, input_identity="promise-request")
        assert route and route["answered_by_event_id"] is None
        return dict(title=self.title, thread=self.thread, protected=self.home, stream=self.stream, phase=phase,
                    inventory=visible, receipts=dict(self.receipts),
                    history={k:list(v) for k,v in self.history.items()}, handoff=self.handoff, pending=True)
