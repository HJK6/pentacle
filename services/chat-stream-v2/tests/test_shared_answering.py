"""End-to-end coverage through the daemon's normal authenticated thread operations."""
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from sessions import VerbError
from test_assistant_composite_addressing import _run
from test_thread_answer import ANSWER, answer, bind, enable, opened, prepare, rpc, save, seat, status
import test_thread_replies as delegated

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
PENDING = "thread.pending-replies"


def test_frozen_saved_reply_does_not_absorb_new_inputs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        sequence = await bind(h, identity)
        one, two = [await save(h, identity, key) for key in ("one", "two")]
        view = await rpc(h, PENDING, seat(h), thread_id=identity, request_id="freeze")
        group, = view["reply_sets"]
        assert group["members"] == ["one", "two"]
        late = await save(h, identity, "three")
        args = dict(answer(one, sequence), reply_set=group["digest"])
        result = await rpc(h, ANSWER, seat(h), request_id="reply", **args)
        assert not result["duplicate"]
        assert [(await status(h, row))["state"] for row in (one, two, late)] == ["answered", "answered", "saved"]
        replay = await rpc(h, ANSWER, seat(h), request_id="retry", **args)
        assert replay["duplicate"] and replay["event_id"] == result["event_id"]
        with pytest.raises(VerbError, match="conflict"):
            await rpc(h, ANSWER, seat(h), request_id="changed", **dict(args, message="Other"))
        with pytest.raises(VerbError, match="conflict"):
            await rpc(h, ANSWER, seat(h), request_id="singleton", **answer(two, sequence))
        timeline = await rpc(h, "timeline", thread=identity, full=True)
        publication, = [r for r in timeline["entries"] if r["subject_kind"] == "publication"]
        assert publication["reply_to_message_ids"] == ["one", "two"]

    _run(tmp_path, journey, front_desk=True)


def test_delegated_ack_and_final_share_one_event_per_phase(tmp_path):
    async def body(h):
        await delegated.prepare(h, commit=False)
        await h.route("b")
        await delegated.classify(h, inputs={key: {"tags": ["thread:" + h.thread]} for key in ("a", "b")})
        group, = (await h.ledger.request(PENDING, {"thread_id": h.thread}, h.lead))["reply_sets"]
        assert group["members"] == ["a", "b"]
        for state in ("acknowledged", "final"):
            args = dict(message_id="a", state=state, message=state, reply_set=group["digest"])
            result = await h.ledger.request("thread.reply", args, h.lead)
            assert (await h.ledger.request("thread.reply", args, h.lead))["duplicate"]
            keys = await h.store.read_feature(lambda c: [r[0] for r in c.execute(
                "SELECT reply_to_message_id FROM v2_assistant_composite_publications WHERE event_id=?",
                (result["event_id"],))])
            assert sorted(keys) == ["a", "b"]
            if state == "acknowledged":
                assert (await h.ledger.request(PENDING, {"thread_id": h.thread}, h.lead))["reply_sets"] == [group]
        assert not (await h.ledger.request(PENDING, {"thread_id": h.thread}, h.lead))["reply_sets"]

    delegated.run(tmp_path, body)


def test_combined_final_cannot_replace_member_answer(tmp_path, monkeypatch):
    import store_routing

    async def body(h):
        await delegated.prepare(h, commit=False)
        other = await h.route("b")
        await delegated.classify(h, inputs={key: {"tags": ["thread:" + h.thread]} for key in ("a", "b")})
        group, = (await h.ledger.request(PENDING, {"thread_id": h.thread}, h.lead))["reply_sets"]
        args = dict(message_id="a", state="final", message="Both", reply_set=group["digest"])
        for invalid in (1, "true"):
            with pytest.raises(ValueError, match="thread_reply_invalid: next_final"):
                await h.ledger.request("thread.reply", dict(args, next_final=invalid), h.lead)
        record = store_routing.record_member_receipts

        def already_answered(conn, stream, event, closing, **kwargs):
            # Exercise the writer's own guard after the earlier selector checks passed.
            assert conn.execute("""UPDATE v2_assistant_composite_routes SET answered_by_event_id=?
                WHERE stream_id=? AND dispatch_id=?""", (event - 1, stream, other["dispatch_id"])).rowcount == 1
            return record(conn, stream, event, closing, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(store_routing, "record_member_receipts", already_answered)
            with pytest.raises(ValueError, match="assistant_publish_reply_unverified"):
                await h.ledger.request("thread.reply", args, h.lead)
        assert not await h.publications(h.dispatch)
        assert not await h.publications(other["dispatch_id"])
        assert (await h.ledger.request(PENDING, {"thread_id": h.thread}, h.lead))["reply_sets"] == [group]
        assert not (await h.ledger.request("thread.reply", args, h.lead))["duplicate"]

    delegated.run(tmp_path, body)


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("case", ["single", "undeclared", "declared", "subset", "late", "handoff",
                                  "restart", "archive", "interrupted", "late-proof", "delayed-filing", "legacy-link"])
def test_native_coverage(tmp_path, monkeypatch, case, provider):
    import test_send_semantics
    from store import Store
    from test_thread_overlap import restart
    import thread_tags as tags
    from codex_rollout_norm import normalize_codex_rollout_record
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "coverage.db")))
    import test_thread_spawn as spawn
    from test_thread_plus_manual import Pane, die
    from test_assistant_composite_addressing import SEAT_A, SEAT_B
    from test_thread_registry import command

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, filing = await spawn.prepare(h)
        pane = Pane()
        monkeypatch.setattr(h.server, "spawnctl", spawn.SpawnCtl(h.store, h.sessions, tmux=pane,
                                                                 machine=spawn._native_machine(tmp_path)))
        async with spawn.clients(h, tmp_path) as (_, (_, phone)), spawn.operator(h, phone) as client:
            await spawn.enable(h)
            first = await client.rpc(spawn.SPAWN, request_id="plus", **spawn.choice())
            tid, chat = first["thread_id"], first["chat"]
            sid = chat["stream_id"]
            auth = dict(token_verified=True, stream_id=sid, session_generation=chat["generation"])
            host, name = sid.split(":", 1)

            async def ingest(role, text, key):
                if provider == "claude":
                    return await spawn.native_event(h, sid, text, role, key)
                payload = {"type": "message", "role": role, "id": key,
                           "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}]}
                if role == "assistant":
                    payload["phase"] = "final_answer"
                event, = normalize_codex_rollout_record(dict(type="response_item", payload=payload,
                                                              timestamp=tags.timestamp()),
                                                        host=host, session_name=name, session_id="same-session")
                stamped = await h.store.stamp_event_with_send_receipt(event)
                return await h.store.append_session_event(sid, stamped, identity=key, limit=100)

            if provider == "codex":
                def change_provider(conn):
                    with conn:
                        conn.execute("UPDATE sessions SET provider='codex' WHERE host=? AND session_name=?", (host, name))
                await h.store.submit(change_provider)
                await h.sessions.refresh()
            paste = h.tmux.paste

            async def native_paste(destination, text, **options):
                await paste(destination, text, **options)
                await ingest("user", text, "input-" + str(len(h.tmux.inputs)))
            monkeypatch.setattr(h.tmux, "paste", native_paste)

            async def send(key):
                result = await client.rpc("send", to_stream_id=sid, request_id=key, optimistic_id=key,
                                          text="Question " + key)
                assert result["submission_confirmed"], result

            await send("a")
            singleton = case in {"single", "delayed-filing", "legacy-link"}
            if not singleton:
                await send("b")
            if case != "delayed-filing":
                await filing.tick()
            if not singleton and case != "undeclared":
                group, = (await ledger.request(PENDING, dict(thread_id=tid), auth))["reply_sets"]
                assert group["members"] == ["a", "b"] and group["kind"] == "native"
                args = dict(message_id="a", next_final=True, reply_set=group["digest"])
                if case == "subset":
                    args["reply_subset"] = ["a"]
                assert not (await ledger.request("thread.reply", args, auth))["duplicate"]
                assert (await ledger.request("thread.reply", args, auth))["duplicate"]
                with pytest.raises(ValueError):
                    await ledger.request("thread.reply", dict(args, message_id="b", reply_subset=["b"]), auth)
            if case == "late":
                await send("c")
            if case == "handoff":
                await command(h, "lead.clear", tid)
                result = await client.rpc("send", to_stream_id=sid, request_id="c", optimistic_id="c", text="No")
                assert result.get("error_code") and h.inputs_at(sid) == 2
            if case == "restart":
                ledger, filing = await restart(h, ledger)
                h.composite.thread_ledger = ledger
                h.server.handlers.update(ledger.wire_handlers())
                assert (await ledger.request("thread.reply", args, auth))["duplicate"]
            if case == "interrupted":
                await ingest("user", "An unbound input", "interruption")
            if case == "late-proof":
                def delay(conn):
                    with conn:
                        # Queue acceptance without its matching USER at the observed frontier.
                        conn.execute("""INSERT INTO v2_send_receipts
                            (to_stream_id,request_id,receipt_id,state,delivery,submission_confirmed,created_at,
                             content_kind,actor_stream_id,actor_trusted,display_text,reason,meta_json)
                            SELECT to_stream_id,'delayed','future',state,delivery,submission_confirmed,created_at,
                                   content_kind,actor_stream_id,actor_trusted,'Future','provider_queued',
                                   json_remove(meta_json,'$._input_proof.proof_event_id')
                            FROM v2_send_receipts WHERE to_stream_id=? AND request_id='a' AND state='landed' LIMIT 1""",
                            (sid,))
                await h.store.submit(delay)
            await ingest("assistant", "Answer", "final")
            for _ in range(2):
                await filing.tick()
            states = await h.store.read_feature(lambda c: dict(c.execute("""SELECT subject_id,reply_state
                FROM v2_thread_filing_state WHERE source='reply' AND subject_stream=?""", (sid,))))
            if case == "late-proof":
                assert states["a"] == states["b"] == "waiting"
                return
            assert set(states) == ({"a"} if singleton else {"a", "b", "c"} if case == "late" else {"a", "b"})
            expected = {"single": ["a"], "legacy-link": ["a"], "delayed-filing": ["a"], "declared": ["a", "b"], "subset": ["a"],
                        "undeclared": ["a", "b"], "restart": ["a", "b"], "archive": ["a", "b"]}.get(case, [])
            assert sorted(k for k in states if states[k] == "filed") == expected
            if expected:
                if case == "legacy-link":
                    def unlink(conn):
                        with conn:
                            conn.execute("DELETE FROM v2_thread_native_members WHERE stream=?", (sid,))
                            conn.execute("DELETE FROM v2_thread_native_finals WHERE stream=?", (sid,))
                    await h.store.submit(unlink)
                await die(h, pane, chat)
                await command(h, "lead.set", tid, stream=SEAT_B, caller=seat(h, SEAT_A))
                if case == "legacy-link":
                    before = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
                    legacy, = [r for r in before["entries"] if r["subject_kind"] == "direct_reply"]
                    assert legacy["text"] == "Answer"
                    async def repair(mode):
                        return await ledger.request("thread.reconcile-replies", dict(mode=mode), seat(h, SEAT_A))
                    assert (await repair("preview"))["changed"][0]["preserved"] == ["a"]
                    assert (await repair("apply"))["changed"][0]["preserved"] == ["a"]
                    assert not (await repair("apply"))["changed"]
                if case == "archive":
                    from retention import RetentionJob, Schema, ensure_archive
                    await ledger.write(lambda c: ensure_archive(c.history_archive_path, Schema(c)))
                    assert (await RetentionJob(h.store).run_pass()).sessions_moved >= 1
            page = await client.rpc("thread_ledger.timeline", thread=tid, full=True)
            replies = [r for r in page["entries"] if r["subject_kind"] == "direct_reply"]
            assert len(replies) == bool(expected)
            if expected:
                assert replies[0]["text"] == "Answer"
                assert replies[0]["reply_to_message_ids"] == expected
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("preserve", [True, False])
def test_reviewed_reconciliation_and_downgrade(tmp_path, monkeypatch, preserve):
    """One singleton, a reviewed pair, then an answer separated by an unrelated final."""
    import copy
    import thread_native
    import thread_tags as tags
    import thread_organization
    import test_thread_spawn as spawn
    from test_thread_plus_manual import Pane, die
    from test_assistant_composite_addressing import SEAT_A

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, filing = await spawn.prepare(h)
        pane = Pane()
        monkeypatch.setattr(h.server, "spawnctl", spawn.SpawnCtl(h.store, h.sessions, tmux=pane,
                                                                 machine=spawn._native_machine(tmp_path)))
        async with spawn.clients(h, tmp_path) as (_, (_, phone)), spawn.operator(h, phone) as client:
            await spawn.enable(h)
            first = await client.rpc(spawn.SPAWN, request_id="repair", **spawn.choice())
            tid, chat = first["thread_id"], first["chat"]
            sid = chat["stream_id"]
            spawn.install_transcript(h, monkeypatch)
            desk = seat(h, SEAT_A)

            async def reconcile(mode, **extra):
                return await ledger.request("thread.reconcile-replies", dict(mode=mode, **extra), desk)

            async def send(key):
                result = await client.rpc("send", to_stream_id=sid, request_id=key, optimistic_id=key, text=key)
                assert result["submission_confirmed"]
                await filing.tick()

            async def final(key):
                return await spawn.native_event(h, sid, "Answer " + key, "assistant", "final-" + key)

            def states(conn):
                return dict(conn.execute("""SELECT subject_id,reply_state FROM v2_thread_filing_state
                    WHERE source='reply' AND subject_stream=?""", (sid,)))

            await send("one")
            a = await final("a")
            with pytest.raises(ValueError, match="unauthorized"):
                await ledger.request("thread.reconcile-replies", {}, seat(h))
            assert (await reconcile("preview"))["changed"] == [dict(event_id=a, members=["one"])]
            assert await h.store.read_feature(states) == {"one": "waiting"}
            receipt, = (await reconcile("apply"))["changed"]
            assert not (await reconcile("apply"))["changed"]
            assert (await reconcile("reverse", journal_id=receipt["journal_id"]))["changed"]
            assert await h.store.read_feature(states) == {"one": "waiting"}
            original = {"prior": "filed"} if preserve else {}
            if preserve:
                await send("prior")
            await send("two")
            # An input nobody claims leaves this turn to the desk's review.
            await spawn.native_event(h, sid, "An unbound input", "user", "unbound")
            await send("three")
            b = await final("b")
            if preserve:
                def legacy(conn):
                    with conn:
                        entry = tags.direct_reply_entry(tags.bound_event(conn, b))
                        tags.add_tags(conn, entry, [("thread", tid)], origin="default")
                        conn.execute("""UPDATE v2_thread_filing_state SET reply_state='filed'
                            WHERE source='reply' AND subject_stream=? AND subject_id='prior'""", (sid,))
                        return entry.subject
                subject = await ledger.write(legacy)
            await send("four")
            unrelated = await final("unrelated")
            c = await final("c")
            held = await reconcile("hold")
            assert len(held["changed"]) == 3
            await filing.tick()
            assert await h.store.read_feature(states) == dict(original, one="filed", two="no_reply", three="no_reply", four="no_reply")
            assert await h.store.read_feature(lambda conn: tid in thread_organization.unanswered(
                conn, ledger.composite_stream, "operator:fixture"))
            assert not (await reconcile("hold"))["changed"]
            assert len((await reconcile("restore"))["changed"]) == 3
            assert not (await reconcile("restore"))["changed"]
            await die(h, pane, chat)

            def manifest(conn):
                members = []
                pairs = [("one", a), ("two", b), ("three", b), ("four", c)]
                if preserve:
                    pairs.append(("prior", b))
                for key, event in pairs:
                    receipts, user = thread_native._proof(conn, sid, key)
                    receipt = next(r for r in receipts if tags.direct_receipt(r))
                    target = tags.bound_event(conn, event)
                    members.append(dict(receipt_row=receipt["receipt_rowid"], receipt_id=receipt["receipt_id"],
                        request_id=key, user=dict(id=user["event_id"], body_sha256=thread_native.body_hash(user)),
                        final=dict(id=event, body_sha256=thread_native.body_hash(target))))
                return dict(stream=sid, thread=tid, generation=chat["generation"], birth=user["session_created_at"],
                            members=members[:4], prior=members[4:], excluded=[unrelated])

            evidence = await h.store.read_history(manifest)
            if preserve:
                with pytest.raises(ValueError, match="conflict"):
                    await reconcile("apply", manifest=dict(evidence, prior=[]))
            wrong = copy.deepcopy(evidence)
            wrong["members"][-1]["final"]["id"] = unrelated
            with pytest.raises(ValueError, match="mismatch"):
                await reconcile("apply", manifest=wrong)
            assert await h.store.read_feature(states) == dict(original, one="filed", two="waiting", three="waiting", four="waiting")
            assert len((await reconcile("preview", manifest=evidence))["changed"]) == 2
            result = await reconcile("apply", manifest=evidence)
            assert [r["event_id"] for r in result["changed"]] == [b, c]
            assert not (await reconcile("apply", manifest=evidence))["changed"]
            links = await h.store.read_feature(lambda conn: dict(conn.execute(
                "SELECT request_id,event_id FROM v2_thread_native_members WHERE stream=?", (sid,))))
            assert links == dict(one=a, two=b, three=b, four=c) | ({"prior": b} if preserve else {})
            assert h.inputs_at(sid) == 4 + int(preserve)
            if preserve:
                key = result["changed"][0]["journal_id"]
                assert (await reconcile("reverse", journal_id=key))["changed"] == [key]
                assert await h.store.read_feature(lambda conn: tags.live_tags(conn, subject)) == [("thread", tid)]
                assert await h.store.read_feature(states) == dict(original, one="filed", two="waiting",
                                                                  three="waiting", four="filed")
                held = await reconcile("hold")
                def changed(conn):
                    with conn:
                        conn.execute("""UPDATE v2_thread_filing_state SET reply_state='filed'
                            WHERE source='reply' AND subject_stream=? AND subject_id='three'""", (sid,))
                await h.store.submit(changed)
                restored = await reconcile("restore")
                assert len(restored["unresolved"]) == len(restored["changed"]) == 1
                assert await h.store.read_feature(states) == dict(original, one="filed", two="waiting",
                                                                  three="filed", four="filed")

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["alias", "voice", "send-now", "hidden", "revoked", "handoff", "fenced", "stage", "prefile", "replaced", "retry", "old-floor", "lead-gap", "retained"])
def test_same_generation_delivery(tmp_path, monkeypatch, case):
    from types import SimpleNamespace
    from test_assistant_composite_addressing import SEAT_A, SEAT_B
    from test_thread_brief import LANE
    from test_thread_direct import install_transcript
    from test_thread_spawn import clients, operator
    import queued_send_now

    if case == "prefile":
        import test_send_semantics
        from store import Store
        monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "prefile.db")))
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        ledger, filing = await prepare(h)
        await enable(h)
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")

        def place_lane(conn):
            with conn:
                conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                             (ledger.composite_stream, LANE))
        await h.store.submit(place_lane)
        desk = seat(h, SEAT_A)
        identity = await opened(h)
        binding = dict(stream_id=SEAT_B, generation=h.gen[SEAT_B])
        await rpc(h, "thread.lead.set", desk, thread_id=identity, stream=SEAT_B)
        await rpc(h, "thread.file", desk, thread_id=identity, home_lane=LANE, expected_filing=0, register_chat=binding)
        host, name = SEAT_B.split(":", 1)
        auth = dict(operator_authenticated=True, operator_principal="operator:fixture")

        async def rebind():
            await rpc(h, "thread.lead.clear", desk, thread_id=identity)
            await rpc(h, "thread.lead.set", desk, thread_id=identity, stream=SEAT_B)

        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            install_transcript(h, monkeypatch)

            async def send(key):
                return await client.rpc("send", to_stream_id=SEAT_B, request_id=key, optimistic_id="same", text="Question")

            if case == "retained":
                import thread_native
                import thread_tags as tags
                from datetime import timedelta
                from test_thread_wake import decide, FUTURE
                from test_thread_direct import native_event
                await decide(h, identity, "defer", "wait", due_at=FUTURE)
                await decide(h, identity, "reopen", "resume")
                assert (await send("past"))["submission_confirmed"]

                def legacy(conn):
                    with conn:
                        conn.execute("""UPDATE v2_send_receipts SET meta_json=json_remove(meta_json,'$._registered_chat')
                            WHERE to_stream_id=? AND request_id='past'""", (SEAT_B,))
                        rows = tags.receipt_rows(conn, "past", SEAT_B).fetchall()
                        when = tags.instant(rows[0]["created_at"])
                        for operation, delta in (("opened", -5), ("lead_set", -4), ("parked", -3), ("reopened", -2)):
                            conn.execute("UPDATE v2_thread_events SET created_at=? WHERE thread_id=? AND operation=?",
                                         (tags.timestamp(when + timedelta(seconds=delta)), identity, operation))
                        parked = dict(rows[0], created_at=tags.timestamp(when - timedelta(seconds=2.5)))
                        assert not thread_native.admission(conn, SEAT_B, [parked])
                        assert thread_native.admission(conn, SEAT_B, rows)
                await ledger.write(legacy)
                await filing.tick()
                await native_event(h, SEAT_B, "Answer", "assistant", "retained-final")
                await filing.tick()
                assert await h.store.read_feature(lambda c: c.execute("""SELECT reply_state FROM v2_thread_filing_state
                    WHERE source='reply' AND subject_stream=? AND subject_id='past'""", (SEAT_B,)).fetchone()[0]) == "filed"
                return
            if case in ("old-floor", "lead-gap"):
                import thread_native
                from test_thread_direct import native_event
                import thread_tags as tags
                assert (await send("past"))["submission_confirmed"]
                await filing.tick()
                await native_event(h, SEAT_B, "First", "assistant", "first-final")
                if case == "lead-gap":
                    await rebind()

                def make_legacy(conn):
                    with conn:
                        conn.execute("""UPDATE v2_send_receipts SET meta_json=json_remove(meta_json,'$._registered_chat')
                            WHERE to_stream_id=? AND request_id='past'""", (SEAT_B,))
                        if case == "old-floor":
                            conn.execute("""UPDATE v2_thread_filing_state SET position=?
                                WHERE source='desk_chat_started' AND subject_id=?""",
                                (tags.send_receipt_high_water(conn), identity))
                            conn.execute("""UPDATE v2_send_receipts SET reason='provider_queued',
                                meta_json=json_remove(meta_json, '$._input_proof.proof_event_id')
                                WHERE to_stream_id=? AND state='landed'""", (SEAT_B,))
                        else:
                            from datetime import timedelta
                            when = tags.instant(conn.execute("""SELECT created_at FROM v2_send_receipts
                                WHERE to_stream_id=? AND request_id='past' ORDER BY rowid LIMIT 1""", (SEAT_B,)).fetchone()[0])
                            for operation, delta in (("lead_cleared", -1), ("lead_set", 1)):
                                conn.execute("""UPDATE v2_thread_events SET created_at=? WHERE sequence=(
                                    SELECT max(sequence) FROM v2_thread_events WHERE thread_id=? AND operation=?)""",
                                    (tags.timestamp(when + timedelta(seconds=delta)), identity, operation))
                            conn.execute("""UPDATE v2_thread_events SET created_at=? WHERE sequence=(
                                SELECT min(sequence) FROM v2_thread_events WHERE thread_id=? AND operation='lead_set')""",
                                (tags.timestamp(when - timedelta(seconds=2)), identity))
                        history = tags.receipt_rows(conn, "past", SEAT_B).fetchall()
                        assert thread_native.admission(conn, SEAT_B, history) is None
                await ledger.write(make_legacy)
                if case == "old-floor":
                    hold = await ledger.request("thread.reconcile-replies", {"mode": "hold"}, desk)
                    assert not hold["changed"]
                    sent = await client.rpc("send", to_stream_id=SEAT_B, request_id="new", optimistic_id="new",
                                            text="Another question")
                    assert sent["submission_confirmed"]
                    await filing.tick()
                    await native_event(h, SEAT_B, "Next", "assistant", "next-final")
                    await filing.tick()
                    assert await h.store.read_feature(lambda c: c.execute(
                        "SELECT reply_state FROM v2_thread_filing_state WHERE source='reply' AND subject_id='new'"
                        ).fetchone()[0]) == "filed"
                return
            if case == "replaced":
                # The desk replaces a lead that has not answered. Its Chat keeps what it already received.
                from test_thread_leads import NEXT, seat as open_seat
                from test_thread_wake import decide
                import thread_native
                import thread_organization
                import thread_tags as tags

                assert (await send("past"))["submission_confirmed"]
                successor = await open_seat(h, NEXT)
                await rpc(h, "thread.lead.set", desk, thread_id=identity, stream=NEXT)
                # A message from between the two assignments is no input of the thread.
                between = await client.rpc("send", to_stream_id=SEAT_B, request_id="between", optimistic_id="between", text="Aside")
                assert between["submission_confirmed"]
                # The first lead returns and is replaced again before anything is filed.
                await rpc(h, "thread.lead.set", desk, thread_id=identity, stream=SEAT_B)
                assert (await client.rpc("send", to_stream_id=SEAT_B, request_id="again", optimistic_id="again",
                                         text="Another"))["submission_confirmed"]
                await rpc(h, "thread.lead.set", desk, thread_id=identity, stream=NEXT)
                shown = await rpc(h, "thread.show", thread_id=identity, include_context=True)
                assert shown["chat"] == dict(stream_id=NEXT, generation=successor["session_generation"])
                assert not (await h.store.read_feature(lambda c: thread_native.registration(
                    c, SEAT_B, [dict(tags.receipt_rows(c, "past", SEAT_B).fetchone(), receipt_rowid=10 ** 9)])))

                def tagged(conn):
                    return [tags.live_tags(conn, ("direct_message", SEAT_B, key)) for key in ("past", "again", "between")]
                for filed in (False, True):
                    if filed:
                        await filing.tick()
                    assert await h.store.read_feature(lambda c: identity in thread_organization.unanswered(
                        c, ledger.composite_stream, "operator:fixture"), slow=True)
                    with pytest.raises(VerbError, match="thread_pending_reply"):
                        await decide(h, identity, "finish", f"close-{filed}", evidence="receipt")
                past, again, between = await h.store.read_feature(tagged)
                assert past == again == [("thread", identity)] and ("thread", identity) not in between
                # Filed, each still proves the assignment it was admitted under.
                def admitted(conn):
                    return [thread_native.admission(conn, SEAT_B, tags.receipt_rows(conn, key, SEAT_B).fetchall())
                            for key in ("past", "again", "between")]
                first, second, outside = await h.store.submit(admitted)
                assert first["assignment_sequence"] < second["assignment_sequence"] and outside is None
                return
            if case == "prefile":
                assert (await send("prefile"))["submission_confirmed"]
                from test_thread_wake import decide
                import thread_organization
                for paired in (False, True):
                    assert await h.store.read_feature(lambda c: identity in thread_organization.unanswered(
                        c, ledger.composite_stream, "operator:fixture"), slow=paired)
                unrelated = await opened(h, "Unrelated")
                assert (await decide(h, unrelated, "finish", "other", evidence="Done"))["state"] == "finished"
                view = await rpc(h, "thread.list", view="open_attention", overview=True, include_context=True)
                assert identity in {row["thread_id"] for row in view["threads"]}
                assert unrelated not in {row["thread_id"] for row in view["threads"]}
                assert not (await rpc(h, "thread.review"))["settled"]
                with pytest.raises(VerbError, match="thread_pending_reply"):
                    await decide(h, identity, "finish", "close", evidence="receipt")
                return
            if case in ("stage", "retry"):
                paste = h.tmux.paste
                if case == "stage":
                    submit = h.comms._submit_send_plan

                    async def stage(plan, **options):
                        async def revoke(*args, **kwargs):
                            h.server.operator_credential_registry.revoke(plan.message["_auth_context"]["credential_id"])
                            return await paste(*args, **kwargs)
                        monkeypatch.setattr(h.tmux, "paste", revoke)
                        return await submit(plan, **options)
                    monkeypatch.setattr(h.comms, "_submit_send_plan", stage)
                else:
                    async def fail(*args, **kwargs):
                        raise VerbError("paste_failed", "load-buffer failed", phase="not_started")
                    monkeypatch.setattr(h.tmux, "paste", fail)
                failure = await send("retry")
                assert not failure.get("submission_confirmed") and h.inputs_at(SEAT_B) == 0, failure
                import thread_organization
                assert not await h.store.read_feature(lambda conn: identity in thread_organization.unanswered(
                    conn, ledger.composite_stream, "operator:fixture"))
                if case == "stage":
                    return
                monkeypatch.setattr(h.tmux, "paste", paste)
                assert (await send("retry"))["submission_confirmed"]
                await filing.tick()
                from test_thread_direct import native_event
                await native_event(h, SEAT_B, "Answer", "assistant", "final-retry")
                await filing.tick()
                assert await h.store.read_feature(lambda conn: conn.execute(
                    "SELECT reply_state FROM v2_thread_filing_state WHERE source='reply' AND subject_stream=? AND subject_id='retry'",
                    (SEAT_B,)).fetchone()[0]) == "filed"
                return
            if case in ("alias", "send-now"):
                assert (await send("original"))["submission_confirmed"]
                assert (await send("first-retry"))["coalesced"]
                await filing.tick()
                assert await h.store.read_feature(lambda conn: [r[0] for r in conn.execute(
                    "SELECT subject_id FROM v2_thread_filing_state WHERE source='reply' AND subject_stream=?",
                    (SEAT_B,))]) == ["original"]
                await rebind()
                if case == "alias":
                    response = await send("second-retry")
                    assert response.get("error_code"), response
                    assert not await h.store.get_send_receipt(SEAT_B, "second-retry")
                else:
                    controller = SimpleNamespace(sessions=h.sessions, comms=h.comms)
                    with pytest.raises(VerbError, match="assignment changed"):
                        await queued_send_now.QueuedSendNow.send(controller, dict(host=host, session_name=name,
                            _auth_context=auth, expected_session_generation=binding["generation"],
                            queued_send_now=dict(original_request_id="original", optimistic_id="same")))
                assert h.inputs_at(SEAT_B) == 1
                await filing.tick()
                return
            if case == "voice":
                op = await h.store.voice_register("operator:fixture", dict(operation_id="voice-test",
                    operation_kind="message", origin_stream_id=SEAT_B, origin_generation=h.gen[SEAT_B], client_build="fixture"))
                await rebind()
                with pytest.raises(VerbError, match="assignment changed"):
                    await h.comms.send(dict(stream_id=SEAT_B, message="Voice", _auth_context=auth,
                        _voice_operation_generation=h.gen[SEAT_B], _voice_chat_assignment=op["data"]["chat_assignment"]))
                assert not h.inputs_at(SEAT_B)
                return
            if case == "fenced":
                paste = h.tmux.paste

                seen = []

                async def attempt_change(*args, **kwargs):
                    try:
                        await h.store.update_session(host, name, visibility="hidden")
                    except Exception as exc:
                        seen.append((type(exc).__name__, str(exc)))
                    await paste(*args, **kwargs)

                monkeypatch.setattr(h.tmux, "paste", attempt_change)
                result = await send("guarded")
                assert seen == [("IntegrityError", "thread_public_append_inflight")]
                assert result.get("submission_confirmed") and h.inputs_at(SEAT_B) == 1, result
                return
            submit = h.comms._submit_send_plan

            async def after_claim(plan, **options):
                if case == "revoked":
                    h.server.operator_credential_registry.revoke(plan.message["_auth_context"]["credential_id"])
                elif case == "hidden":
                    await h.store.update_session(host, name, visibility="hidden")
                else:
                    await rebind()
                return await submit(plan, **options)

            monkeypatch.setattr(h.comms, "_submit_send_plan", after_claim)
            result = await send("changed")
            assert not result.get("submission_confirmed") and not h.inputs_at(SEAT_B), result
            claim = await h.store.get_send_receipt(SEAT_B, "changed")
            assert claim["state"] == "not_landed"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("change", ["stop", "assignment", "partial"])
def test_frozen_reply_rechecks_every_member_before_publication(tmp_path, monkeypatch, change):
    from test_assistant_composite_addressing import SEAT_A, SEAT_B
    import thread_answer

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        seq = await bind(h, identity)
        a, b = [await save(h, identity, key) for key in ("a", "b")]
        group, = (await rpc(h, PENDING, seat(h), thread_id=identity))["reply_sets"]
        if change == "stop":
            def stop(conn):
                with conn:
                    conn.execute("UPDATE v2_assistant_composite_routes SET error_code=? WHERE dispatch_id=?",
                                 (thread_answer.STOP, b["dispatch_id"]))
            await h.store.submit(stop)
        elif change == "assignment":
            await rpc(h, "thread.lead.clear", seat(h, SEAT_A), thread_id=identity)
            seq = await bind(h, identity, SEAT_B)
        else:
            await rpc(h, ANSWER, seat(h), request_id="single", **answer(b, seq))
        with pytest.raises(VerbError):
            await rpc(h, ANSWER, seat(h), request_id="stale", reply_set=group["digest"], **answer(a, seq))
        assert (await status(h, a))["state"] == "saved"
        assert (await status(h, b))["state"] == ("answered" if change == "partial" else "saved")

    _run(tmp_path, journey, front_desk=True)


def test_grouped_delegated_final_preserves_dated_promise_until_explicit_close(tmp_path, monkeypatch):
    from test_thread_promises import SWITCH, pending, post, setup

    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setattr("thread_promises.ready", lambda conn, stream, store: True)

    async def journey(h):
        setup(h)
        await delegated.prepare(h, commit=False)
        await h.route("b")
        await delegated.classify(h, inputs={key: {"tags": ["thread:" + h.thread]} for key in ("a", "b")})
        promised = await post(h, "plan", owes="Send the build link", owes_due="+1h")
        before, = await pending(h)
        group, = (await h.ledger.request(PENDING, {"thread_id": h.thread}, h.lead))["reply_sets"]
        assert group["members"] == ["a", "b"]
        for state in ("acknowledged", "final"):
            args = dict(message_id="a", state=state, message=state, reply_set=group["digest"])
            await h.ledger.request("thread.reply", args, h.lead)
            assert await pending(h) == [before]
        assert not (await h.ledger.request(PENDING, {"thread_id": h.thread}, h.lead))["reply_sets"]
        closed = await post(h, "link", "The link is ready.", closes=[promised["owed_id"]], expected_revision=1)
        assert closed["closed_owed_ids"] == [promised["owed_id"]] and not await pending(h)

    delegated.run(tmp_path, journey)


@asynccontextmanager
async def plus_chat(h, tmp_path, monkeypatch):
    """An operator's Chat with its seat's native transcript. Every step can restart the daemon."""
    import test_thread_spawn as spawn
    from claude_jsonl_norm import normalize_claude_jsonl_record
    from sessions import VerbError
    from test_assistant_composite_addressing import SEAT_A
    from test_thread_overlap import restart
    from test_thread_plus_manual import Pane
    import thread_organization
    import thread_tags as tags

    ledger, filing = await spawn.prepare(h)
    pane = Pane()
    monkeypatch.setattr(h.server, "spawnctl", spawn.SpawnCtl(h.store, h.sessions, tmux=pane,
                                                             machine=spawn._native_machine(tmp_path)))
    async with spawn.clients(h, tmp_path) as ((_, desktop), (_, phone)), spawn.operator(h, phone) as client, \
            spawn.operator(h, desktop) as other:
        await spawn.enable(h)
        opened_chat = await client.rpc(spawn.SPAWN, request_id="plus", **spawn.choice())
        tid, chat = opened_chat["thread_id"], opened_chat["chat"]
        sid = chat["stream_id"]
        host, name = sid.split(":", 1)
        c = SimpleNamespace(h=h, tid=tid, chat=chat, sid=sid, ledger=ledger, filing=filing, pane=pane, client=client,
                            other=other, desk=seat(h, SEAT_A), queued=False, lost=False, copy_mode=False)
        paste = h.tmux.paste

        async def ingest(text, key):
            if not c.queued:
                return await spawn.native_event(h, sid, text, "user", key)
            event, = normalize_claude_jsonl_record({
                "type": "attachment", "sessionId": "native-" + name, "uuid": key, "timestamp": tags.timestamp(),
                "attachment": {"type": "queued_command", "origin": {"kind": "human"}, "prompt": text}},
                host=host, session_name=name)
            assert event["kind"] == "USER" and event["raw"]["subtype"] == "queued-command"
            return await h.store.append_session_event(
                sid, await h.store.stamp_event_with_send_receipt(event), identity=key, limit=100)

        async def native_paste(destination, text, **options):
            if c.copy_mode:
                return "pane_in_mode"
            await paste(destination, text, **options)
            if c.lost:
                raise VerbError("paste_failed", "transport lost", phase="body_maybe_pasted")
            if destination == name:
                await ingest(text, "input-" + str(len(h.tmux.inputs)))
        monkeypatch.setattr(h.tmux, "paste", native_paste)

        async def send(key, device=client):
            return await device.rpc("send", to_stream_id=sid, request_id=key, optimistic_id=key, text="Question " + key)

        async def final(key="final"):
            return await spawn.native_event(h, sid, "Answer " + key, "assistant", key)

        async def restarted():
            c.ledger, c.filing = await restart(h, c.ledger)
            h.composite.thread_ledger = c.ledger
            h.server.handlers.update(c.ledger.wire_handlers())

        async def states():
            return await h.store.read_feature(lambda conn: dict(conn.execute("""SELECT subject_id,reply_state
                FROM v2_thread_filing_state WHERE source='reply' AND subject_stream=?""", (sid,))))

        async def links():
            return await h.store.read_feature(lambda conn: dict(conn.execute(
                "SELECT request_id,event_id FROM v2_thread_native_members WHERE stream=?", (sid,))))

        async def blocked():
            """Closing and cleanup read this on the writer, the overview on a reader."""
            def read(conn):
                return tid in thread_organization.unanswered(conn, c.ledger.composite_stream, "operator:fixture")
            result = await c.ledger.write(read)
            assert await h.store.read_feature(read) == result
            return result
        c.__dict__.update(ingest=ingest, send=send, final=final, restart=restarted, states=states, links=links,
                          blocked=blocked)
        yield c


def file_store(tmp_path, monkeypatch):
    import test_send_semantics
    from store import Store
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "turn.db")))


@pytest.mark.parametrize("case", ["two", "three", "tell", "queued-tell", "queued-send",
                                  "single-tell", "single-queued-tell"])
def test_one_final_answers_every_message_of_its_turn(tmp_path, monkeypatch, case):
    from test_assistant_composite_addressing import SENDER
    from test_thread_wake import decide
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            keys = ["a", "b", "c"] if case == "three" else ["a"] if case.startswith("single") else ["a", "b"]
            for key in keys:
                assert (await c.send(key))["submission_confirmed"]
                await c.filing.tick()
                await c.restart()
                if key == "a" and case not in {"two", "three"}:
                    c.queued = "queued" in case
                    peer = dict(to_stream_id=c.sid, from_stream_id=SENDER, _auth_context=h.peer())
                    if case == "queued-send":
                        await h.server._on_send(dict(peer, text="Peer input", request_id="peer"))
                    else:
                        await h.server._on_tell(dict(peer, text="Peer input", tell_id="peer"))
                    c.queued = False
                    row = (await h.store.fetch_session_event_tail(c.sid, limit=1))[0]
                    assert row["kind"] == ("USER" if "queued" in case else "TELL") and "Peer input" in row["text"]
            assert await c.blocked()
            event = await c.final()
            await c.restart()
            for _ in range(2):
                await c.filing.tick()
            assert await c.states() == dict.fromkeys(keys, "filed")
            assert await c.links() == dict.fromkeys(keys, event)
            assert await h.store.read_feature(lambda conn: [r[0] for r in conn.execute(
                "SELECT selector FROM v2_thread_native_finals")]) == ["singleton" if len(keys) == 1 else "turn"]
            assert (await decide(h, c.tid, "finish", "done", evidence="Answered"))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["after-final", "unverified", "queued-unverified", "forgotten-tell",
                                  "other-lead", "other-sender"])
def test_a_turn_without_exact_proof_stays_waiting(tmp_path, monkeypatch, case):
    from test_assistant_composite_addressing import SENDER
    from test_thread_registry import command
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            assert (await c.send("a"))["submission_confirmed"]
            await c.filing.tick()
            if case == "after-final":
                first = await c.final("first")
            elif case.endswith("unverified"):
                # Nothing proves who wrote this. It may be the operator's, without its stamp.
                c.queued = case.startswith("queued")
                await c.ingest("An input nobody claims", "unclaimed")
                c.queued = False
            elif case == "forgotten-tell":
                # Its text still carries the tell ID, but a person can paste that.
                await h.server._on_tell(dict(to_stream_id=c.sid, from_stream_id=SENDER, _auth_context=h.peer(),
                                             text="Peer input", tell_id="peer"))

                def forget(conn):
                    with conn:
                        assert conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id='peer'").rowcount == 1
                await h.store.submit(forget)
            elif case == "other-lead":
                await command(h, "lead.clear", c.tid)
                await command(h, "lead.set", c.tid, stream=c.sid, caller=c.desk)
            assert (await c.send("b", c.other if case == "other-sender" else c.client))["submission_confirmed"]
            for _ in range(2):
                await c.filing.tick()
            if case == "after-final":
                assert await c.states() == {"a": "filed", "b": "waiting"} and await c.blocked()
                second = await c.final("second")
                await c.filing.tick()
                assert await c.links() == {"a": first, "b": second} and not await c.blocked()
                return
            await c.final()
            for _ in range(2):
                await c.filing.tick()
            assert await c.states() == {"a": "waiting", "b": "waiting"}
            assert not await c.links() and await c.blocked()

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["filing", "reviewed", "retry"])
def test_one_final_answers_queued_messages_that_an_agent_quotes(tmp_path, monkeypatch, case):
    """Two messages waited, one tell repeats both, and the turn holds a third. In `retry` nothing waited:
    each first attempt was refused before any input, and its Retry was confirmed at once."""
    import thread_native
    import thread_tags as tags
    from test_assistant_composite_addressing import SENDER
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            stamp, paste = h.store.stamp_event_with_send_receipt, h.tmux.paste

            async def ingest_step(event):
                event, = await h.store.prepare_native_input_events([event])  # every input here stays one row
                return await stamp(event)
            monkeypatch.setattr(h.store, "stamp_event_with_send_receipt", ingest_step)

            async def refuse(*args, **kwargs):
                raise VerbError("paste_failed", "load-buffer failed", phase="not_started")

            users = {}
            for key in ("a", "b"):
                if case == "retry":
                    monkeypatch.setattr(h.tmux, "paste", refuse)
                    first = await c.send(key)
                    monkeypatch.setattr(h.tmux, "paste", paste)
                    second = await c.send(key)
                    assert first["delivery"] == "not_landed" and first["receipt_id"] != second["receipt_id"]
                    assert second["submission_confirmed"]
                    users[key] = (await h.store.fetch_session_event_tail(c.sid, limit=1))[0]["daemon_seq"]
                    continue
                c.lost = True
                assert (await c.send(key))["delivery"] == "committed_pending_proof"
                c.lost, c.queued = False, True
                users[key] = await c.ingest("Question " + key, "queued-" + key)
                c.queued = False
                landed = await h.store.get_send_receipt(c.sid, key)
                assert (landed["delivery"], landed["reason"]) == ("landed", "provider_queued")
            await h.server._on_tell(dict(to_stream_id=c.sid, from_stream_id=SENDER, _auth_context=h.peer(),
                                         text='Both "Question a" and "Question b" still wait.', tell_id="quote"))
            assert (await c.send("c"))["submission_confirmed"]
            users["c"] = (await h.store.fetch_session_event_tail(c.sid, limit=1))[0]["daemon_seq"]
            await c.filing.tick()
            assert await c.states() == dict.fromkeys(users, "waiting")
            event = await c.final()
            if case == "reviewed":
                def manifest(conn):
                    target, members = tags.bound_event(conn, event), []
                    for key, number in users.items():
                        user = tags.bound_event(conn, number)
                        receipt = [r for r in tags.receipt_rows(conn, key, c.sid) if tags.proven_receipt(r)][-1]
                        members.append(dict(
                            receipt_row=receipt["receipt_rowid"], receipt_id=receipt["receipt_id"], request_id=key,
                            user=dict(id=number, body_sha256=thread_native.body_hash(user)),
                            final=dict(id=event, body_sha256=thread_native.body_hash(target))))
                    return dict(stream=c.sid, thread=c.tid, generation=c.chat["generation"],
                                birth=target["session_created_at"], members=members)
                evidence = await h.store.read_history(manifest)
                for mode in ("preview", "apply"):
                    change, = (await c.ledger.request("thread.reconcile-replies", dict(
                        mode=mode, manifest=evidence), c.desk))["changed"]
                    assert (change["event_id"], change["members"]) == (event, ["a", "b", "c"])
            for _ in range(2):
                await c.filing.tick()
                await c.restart()
            assert await c.links() == dict.fromkeys(users, event)
            assert await c.states() == dict.fromkeys(users, "filed") and not await c.blocked()

    _run(tmp_path, journey, front_desk=True)


async def ambiguous_native_turn(c):
    """Three claims, one unverified input and one real final. No implicit coverage."""
    for key in ("a", "b", "c"):
        assert (await c.send(key))["submission_confirmed"]
        await c.filing.tick()
        if key == "a":
            await c.ingest("An input nobody claims", "unclaimed")
    event = await c.final()
    for _ in range(2):
        await c.filing.tick()
    assert await c.states() == dict.fromkeys("abc", "waiting")
    assert not await c.links() and await c.blocked()
    return event


def test_past_native_blocker_is_separate_from_pending_replies(tmp_path, monkeypatch):
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            auth = dict(token_verified=True, stream_id=c.sid, session_generation=c.chat["generation"])

            async def pending():
                return await c.ledger.request(PENDING, dict(thread_id=c.tid), auth)

            await ambiguous_native_turn(c)
            view = await pending()
            assert view["reply_sets"] == [] and view["next_cursor"] is None
            assert view["native_review_required"] is True
            assert "review_evidence" not in view
            await c.ledger.request("thread.reconcile-replies", dict(mode="hold"), c.desk)
            assert await c.states() == dict.fromkeys("abc", "no_reply")
            await c.restart()
            assert (await c.send("live"))["submission_confirmed"]
            await c.filing.tick()
            view = await pending()
            group, = view["reply_sets"]
            assert group["kind"] == "native" and group["members"] == ["live"]
            assert view["native_review_required"] is True and "review_evidence" not in view
            event = await c.final("live-final")
            await c.filing.tick()
            assert await c.links() == {"live": event} and await c.blocked()

    _run(tmp_path, journey, front_desk=True)


def test_only_desk_preview_exposes_native_review_evidence(tmp_path, monkeypatch):
    import thread_native
    import thread_tags as tags
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            auth = dict(token_verified=True, stream_id=c.sid, session_generation=c.chat["generation"])
            verb = "thread.reconcile-replies"

            async def reconcile(mode, **extra):
                return await c.ledger.request(verb, dict(mode=mode, **extra), c.desk)

            event = await ambiguous_native_turn(c)
            with pytest.raises(ValueError, match="unauthorized"):
                await c.ledger.request(verb, dict(mode="preview"), auth)
            assert "review_evidence" not in await reconcile("apply")
            assert not await c.links() and await c.blocked()

            def evidence(conn):
                target = tags.bound_event(conn, event)
                result = []
                for key in "abc":
                    receipts, user = thread_native._proof(conn, c.sid, key)
                    receipt = next(r for r in receipts if tags.proven_receipt(r))
                    result.append(dict(stream=c.sid, thread=c.tid, generation=c.chat["generation"],
                                       birth=user["session_created_at"], request_id=key,
                                       receipt_row=receipt["receipt_rowid"], receipt_id=receipt["receipt_id"],
                                       user=dict(id=user["event_id"], body_sha256=thread_native.body_hash(user)),
                                       final=dict(id=event, body_sha256=thread_native.body_hash(target))))
                return result

            rows = await h.store.read_history(evidence)
            preview = await reconcile("preview", limit=1)
            assert not preview["changed"] and preview["unresolved"] == [dict(stream=c.sid, request_id="a")]
            assert preview["review_evidence"] == rows[:1]
            tail = await reconcile("preview", cursor=preview["next_cursor"])
            assert tail["review_evidence"] == rows[1:] and not await c.links()
            # Individual references cannot be submitted as a reviewed group.
            with pytest.raises(ValueError, match="manifest_invalid"):
                await reconcile("apply", manifest=rows[0])
            scope = ("stream", "thread", "generation", "birth")
            manifest = {k: rows[0][k] for k in scope}
            manifest["members"] = [{k: v for k, v in row.items() if k not in scope} for row in rows]
            checked, = (await reconcile("preview", manifest=manifest))["changed"]
            assert checked == dict(event_id=event, members=list("abc"), preserved=[])
            assert not await c.links() and await c.blocked()
            await reconcile("apply", manifest=manifest)
            assert await c.links() == dict.fromkeys("abc", event) and not await c.blocked()
            assert (await c.send("live"))["submission_confirmed"]
            await c.filing.tick()
            assert not (await reconcile("preview")).get("review_evidence")
            view = await c.ledger.request(PENDING, dict(thread_id=c.tid), auth)
            assert not view.get("native_review_required") and view["reply_sets"][0]["members"] == ["live"]

    _run(tmp_path, journey, front_desk=True)


def test_desk_finish_names_only_the_blocking_native_requests(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_direct import native_event
    from test_thread_expected_chat import send, thread
    from test_thread_record import rpc, show
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with thread(h, tmp_path, monkeypatch):
            before = (await show(h, h.thread))["revision"]
            for key in "abc":
                sent = await send(h, key, text="Question " + key)
                assert sent.get("delivery") == "landed", sent
                await h.filing.tick()
                if key == "a":
                    await native_event(h, SEAT_B, "An input nobody claims", "user", "unclaimed")
            await native_event(h, SEAT_B, "Answer", "assistant", "final")
            for _ in range(2):
                await h.filing.tick()

            def pending(conn):
                return dict(conn.execute("""SELECT subject_id,reply_state FROM v2_thread_filing_state
                    WHERE source='reply' AND subject_stream=?""", (SEAT_B,)))

            assert await h.store.read_feature(pending) == dict.fromkeys("abc", "waiting")
            current = (await show(h, h.thread))["revision"]
            assert current != before

            async def refused(caller, revision):
                with pytest.raises(VerbError) as error:
                    await rpc(h, "thread.finish", caller, thread_id=h.thread, request_id="finish",
                              reason="Operator cleanup", ruling_message_id="a", expected_revision=revision)
                return error.value

            denied = await refused(seat(h, SEAT_B), current)
            assert denied.code == "thread_ledger_unauthorized" and str(denied) == denied.code
            stale = await refused(h.desk, before)
            assert stale.code == "thread_revision_conflict" and str(stale) == stale.code
            blocked = await refused(h.desk, current)
            assert blocked.code == "thread_pending_reply"
            assert (await show(h, h.thread))["revision"] == current
            assert await h.store.read_feature(pending) == dict.fromkeys("abc", "waiting")
            assert not await h.store.read_feature(lambda conn: conn.execute(
                "SELECT 1 FROM v2_thread_native_members WHERE stream=?", (SEAT_B,)).fetchone())
            assert str(blocked) == 'thread_pending_reply: blocking_message_ids=["a","b","c"]'

    _run(tmp_path, journey, front_desk=True)


def test_reconcile_settles_an_older_turn_without_a_manifest(tmp_path, monkeypatch):
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            for key in ("a", "b"):
                assert (await c.send(key))["submission_confirmed"]
                await c.filing.tick()
            event = await c.final()

            def expire(conn):
                with conn:
                    conn.execute("UPDATE v2_thread_filing_state SET reply_state='no_reply' WHERE source='reply'")
            await h.store.submit(expire)

            async def reconcile(mode, **extra):
                return await c.ledger.request("thread.reconcile-replies", dict(mode=mode, **extra), c.desk)
            preview = await reconcile("preview")
            assert preview["changed"] == [dict(event_id=event, members=["a", "b"])] and not preview["unresolved"]
            assert not await c.links()
            applied = await reconcile("apply")
            assert not applied["unresolved"] and await c.links() == {"a": event, "b": event}
            assert not await c.blocked()
            again = await reconcile("apply")
            assert not again["changed"] and not again["unresolved"]
            receipt, = applied["changed"]
            assert (await reconcile("reverse", journal_id=receipt["journal_id"]))["changed"]
            assert await c.states() == {"a": "no_reply", "b": "no_reply"} and not await c.links()

    _run(tmp_path, journey, front_desk=True)


def test_reconcile_applies_a_turn_once_over_several_pages(tmp_path, monkeypatch):
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            for key in ("a", "b"):
                assert (await c.send(key))["submission_confirmed"]
                await c.filing.tick()
            event = await c.final()

            async def pages(mode):
                items, cursor = [], 0
                while cursor is not None:
                    page = await c.ledger.request("thread.reconcile-replies",
                                                  dict(mode=mode, limit=1, cursor=cursor), c.desk)
                    assert not page["unresolved"]
                    items.extend(page["changed"])
                    cursor = page["next_cursor"]
                return items
            # Each page of a preview stands alone, so the turn shows on both.
            assert await pages("preview") == [dict(event_id=event, members=["a", "b"])] * 2
            assert not await c.links()
            receipt, = await pages("apply")
            assert await c.links() == {"a": event, "b": event}
            assert (await c.ledger.request("thread.reconcile-replies", dict(
                mode="reverse", journal_id=receipt["journal_id"]), c.desk))["changed"]
            assert not await c.links() and await c.states() == {"a": "waiting", "b": "waiting"}

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("arrivals", [1, 2])
def test_retry_after_an_attempt_that_never_arrived(tmp_path, monkeypatch, arrivals):
    import json
    import thread_filing
    import thread_native
    import thread_tags as tags
    from store import physical_send_user_occurrence
    from test_thread_wake import decide
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            c.copy_mode = True
            first = await c.send("a")
            assert (first["delivery"], first["reason"]) == ("not_landed", "pane_in_mode"), first
            c.copy_mode = False
            await c.filing.tick()
            assert await c.blocked()
            second = await c.send("a")
            assert second["submission_confirmed"] and second["receipt_id"] != first["receipt_id"], second
            if arrivals == 2:
                await c.ingest("Question a", "first-after-all")
            event = await c.final()
            for _ in range(2):
                await c.filing.tick()
                await c.restart()
            if arrivals == 2:
                assert not await c.links() and await c.blocked()
                return
            assert await c.links() == {"a": event} and not await c.blocked()

            def other_callers(conn):
                """Only a registered Chat's own proof rules out the first attempt."""
                rows, source = thread_native._proof(conn, c.sid, "a")
                receipt = next(r for r in rows if r["receipt_id"] == second["receipt_id"] and tags.proven_receipt(r))
                wire = json.loads(receipt["meta_json"])["_input_proof"]["wire_text"]
                pair = "a", second["receipt_id"]
                assert source and physical_send_user_occurrence(
                    conn, c.sid, pair, wire, superseded={first["receipt_id"]}).anchor == source["event_id"]
                assert physical_send_user_occurrence(conn, c.sid, pair, wire) is None
                assert thread_filing._proven_input(conn, rows, c.sid, tags.archived_event_table(conn)) is None
            await h.store.read_history(other_callers)
            assert (await decide(h, c.tid, "finish", "done", evidence="Answered"))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("lead", ["same", "replaced-inside", "replaced-after", "closed"])
def test_unproven_send_blocks_until_its_deadline_and_again_after_late_proof(tmp_path, monkeypatch, lead):
    """Shown as not confirmed, it owes no answer. Proof that arrives later does."""
    import time
    import thread_native
    import thread_tags as tags
    from outbound_notices import PROOF_SETTLE_S, _iso_from_epoch
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_plus_manual import die
    from test_thread_registry import command
    from test_thread_wake import decide
    from v2_runtime import iso_now
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            async def replace():
                if lead == "closed":
                    # A witnessed death ends the attempt itself: no proof can follow.
                    await h.store.mark_closed(*c.sid.split(":"), closed_at=iso_now(), pane_status="pane_dead",
                                              expected_generation=c.chat["generation"], close_kind="session_close",
                                              death_evidence="terminated")
                    await h.sessions.refresh()
                else:
                    await die(h, c.pane, c.chat)
                await command(h, "lead.set", c.tid, stream=SEAT_B, caller=c.desk)

            async def settled():
                for _ in range(2):
                    await c.filing.tick()
                    await c.restart()
                return not await c.blocked()

            c.lost = True
            sent = await c.send("lost")
            assert not sent["submission_confirmed"] and sent["delivery"] == "committed_pending_proof", sent
            c.lost = False
            assert not await settled()
            if lead in {"replaced-inside", "closed"}:
                await replace()
                assert not await settled()
            with pytest.raises(VerbError, match="thread_pending_reply"):
                await decide(h, c.tid, "finish", "early", evidence="None")
            if lead == "closed":
                receipt = await h.store.get_send_receipt(c.sid, "lost")
                assert (receipt["state"], receipt["reason"]) == ("not_landed", "seat_closed_unproven")

                def age(conn):
                    with conn:
                        conn.execute("UPDATE v2_send_receipts SET created_at=? WHERE request_id='lost'",
                                     (_iso_from_epoch(time.time() - PROOF_SETTLE_S - 60),))
                await h.store.submit(age)
            else:
                receipt = await h.store.reconcile_send_receipt(c.sid, "lost", settle_unproved_before=time.time() + 1)
                assert receipt["delivery"] == "unproved_after_deadline"
            if lead == "replaced-after":
                await replace()
            assert await settled()
            if lead == "closed":
                assert (await decide(h, c.tid, "finish", "done", evidence="None"))["state"] == "finished"
                return
            if lead == "same":
                # The same request is never sent twice, so a Retry changes nothing.
                again = await c.send("lost")
                assert again["coalesced"] and h.inputs_at(c.sid) == 1
                assert await settled()
            await c.ingest("Question lost", "late-user")
            assert (await h.store.get_send_receipt(c.sid, "lost"))["late_proof"] is True
            assert await c.blocked()
            assert not await settled()
            with pytest.raises(VerbError, match="thread_pending_reply"):
                await decide(h, c.tid, "finish", "late", evidence="None")
            assert await c.states() == {"lost": "waiting"}
            event = await c.final()
            if lead != "same":
                # The registered lead is gone, so only the desk's review can link the answer.
                assert not await settled()

                def manifest(conn):
                    receipts, user = thread_native._proof(conn, c.sid, "lost")
                    receipt = next(r for r in receipts if tags.proven_receipt(r))
                    target = tags.bound_event(conn, event)
                    return dict(stream=c.sid, thread=c.tid, generation=c.chat["generation"],
                        birth=user["session_created_at"], members=[dict(
                            receipt_row=receipt["receipt_rowid"], receipt_id=receipt["receipt_id"], request_id="lost",
                            user=dict(id=user["event_id"], body_sha256=thread_native.body_hash(user)),
                            final=dict(id=event, body_sha256=thread_native.body_hash(target)))])
                await c.ledger.request("thread.reconcile-replies", dict(
                    mode="apply", manifest=await h.store.read_history(manifest)), c.desk)
                assert await settled() and await c.links() == {"lost": event}
                return
            assert await settled()
            assert await c.links() == {"lost": event}
            await die(h, c.pane, c.chat)
            await command(h, "lead.set", c.tid, stream=SEAT_B, caller=c.desk)
            page = await c.client.rpc("thread_ledger.timeline", thread=c.tid, full=True)
            assert {r["full_text"] and r["text"] for r in page["entries"] if r["subject_kind"].startswith("direct_")} == {
                "Question lost", "Answer final"}
            assert (await decide(h, c.tid, "finish", "done", evidence="Answered"))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)


async def settle_lost(c, key="lost"):
    """A send whose receiver proved nothing before the deadline."""
    import time

    c.lost = True
    sent = await c.send(key)
    assert sent["delivery"] == "committed_pending_proof", sent
    c.lost = False
    receipt = await c.h.store.reconcile_send_receipt(c.sid, key, settle_unproved_before=time.time() + 1)
    assert receipt["delivery"] == "unproved_after_deadline"
    await c.filing.tick()
    assert not await c.blocked() and not await c.states()
    return sent


async def late_rows(c, key="lost"):
    return await c.h.store.submit(lambda conn: [row[0] for row in conn.execute(
        "SELECT reason FROM v2_send_receipts WHERE request_id=? AND reason LIKE 'late_proof:%'", (key,))])


@pytest.mark.parametrize("case", ["queued", "queued-restart", "finished", "queued-finished"])
def test_an_input_after_the_deadline_waits_for_its_answer(tmp_path, monkeypatch, case):
    from test_thread_wake import decide, show
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            sent = await settle_lost(c)
            state = "finished" if "finished" in case else "open"
            if state == "finished":
                assert (await decide(h, c.tid, "finish", "first", evidence="None"))["state"] == "finished"
            if case != "queued":
                await c.restart()
            c.queued = case.startswith("queued")
            anchor = await c.ingest("Question lost", "late-user")
            event = (await h.store.fetch_session_event_tail(c.sid, limit=1))[0]
            assert (event["request_id"], event["receipt_id"]) == ("lost", sent["receipt_id"])
            assert (event["raw"].get("subtype") == "queued-command") is c.queued
            assert await late_rows(c) == ["late_proof:native_user_proof"]
            receipt = await h.store.get_send_receipt(c.sid, "lost")
            assert receipt["late_proof"] is True and receipt["state"] == "accepted" and not receipt["submission_confirmed"]
            # A second reading of the same transcript records nothing new.
            assert await c.ingest("Question lost", "late-user") is None
            assert len(await late_rows(c)) == 1
            assert await c.blocked()
            await c.filing.tick()
            assert (await show(h, c.tid))["state"] == state
            assert await c.states() == {"lost": "waiting"} and await c.blocked()
            if state == "open":
                with pytest.raises(VerbError, match="thread_pending_reply"):
                    await decide(h, c.tid, "finish", "late", evidence="None")
            answer = await c.final()
            for _ in range(2):
                await c.filing.tick()
                await c.restart()
            if state == "finished":
                # Finishing released the lead, so this final proves nothing about the message.
                assert not await c.links() and await c.states() == {"lost": "waiting"} and await c.blocked()
                assert (await show(h, c.tid))["state"] == "finished"
            else:
                assert await c.links() == {"lost": answer} and not await c.blocked()

            def bound(conn):
                import thread_native
                return thread_native._proof(conn, c.sid, "lost")[1]["event_id"]
            assert await h.store.read_history(bound) == anchor

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["wrong-receipt", "wrong-request", "unstamped", "earlier-generation", "twice", "peer"])
def test_a_queued_input_without_exact_proof_stays_unproved(tmp_path, monkeypatch, case):
    from store import iso_now
    from test_assistant_composite_addressing import SENDER
    import time
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            if case == "peer":
                c.lost = True
                await h.server._on_send(dict(to_stream_id=c.sid, from_stream_id=SENDER, _auth_context=h.peer(),
                                             text="Peer input", request_id="lost"))
                c.lost = False
                wire = h.tmux.inputs[-1][1]
                assert (await h.store.reconcile_send_receipt(
                    c.sid, "lost", settle_unproved_before=time.time() + 1))["delivery"] == "unproved_after_deadline"
            else:
                await settle_lost(c)
                wire = "Question lost"
            stamp = h.store.stamp_event_with_send_receipt

            async def changed(event):
                event = await stamp(event)
                if case == "wrong-receipt":
                    event["receipt_id"] = "another-receipt"
                elif case == "wrong-request":
                    event["request_id"] = "another-request"
                elif case == "unstamped":
                    event = {k: v for k, v in event.items() if k not in {"request_id", "receipt_id"}}
                return event
            monkeypatch.setattr(h.store, "stamp_event_with_send_receipt", changed)
            if case == "earlier-generation":
                # The same words in a later life of the seat prove nothing about the earlier one.
                await h.store.mark_closed(*c.sid.split(":"), closed_at=iso_now(), pane_status="pane_dead",
                                          expected_generation=c.chat["generation"])
                await h.store.open_session(*c.sid.split(":"), provider="claude", pane_status="pane_alive")
            c.queued = True
            await c.ingest(wire, "late-user")
            if case == "twice":
                # The first arrival is proof. The second makes it ambiguous, so it answers nothing by itself.
                await c.ingest(wire, "late-user-again")
                assert len(await late_rows(c)) == 1
                await c.filing.tick()
                await c.final()
                await c.filing.tick()
                assert not await c.links() and await c.blocked()
                return
            await c.filing.tick()
            assert await late_rows(c) == [] == list(await c.states())
            assert (await h.store.get_send_receipt(c.sid, "lost"))["delivery"] == "unproved_after_deadline"

    _run(tmp_path, journey, front_desk=True)


def test_a_late_proof_behind_the_cursor_is_filed_once(tmp_path, monkeypatch):
    """An earlier version moved its receipts cursor past late proofs without filing them."""
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            assert (await c.send("answered"))["submission_confirmed"]
            await c.filing.tick()
            first = await c.final("first")
            await c.filing.tick()
            assert await c.links() == {"answered": first}

            c.lost = True
            await c.send("lost")
            compact = await h.server._on_send(dict(to_stream_id=c.sid, from_stream_id=c.sid, text="/compact",
                                                   request_id="agent", _auth_context=await own(c)))
            c.lost = False
            assert compact["delivery"] == "committed_pending_proof", compact
            import time
            for key in ("lost", "agent"):
                assert (await h.store.reconcile_send_receipt(
                    c.sid, key, settle_unproved_before=time.time() + 1))["delivery"] == "unproved_after_deadline"
            await c.ingest("Question lost", "late-lost")
            assert await late_rows(c)

            def passed(conn):
                with conn:
                    # The agent's own command was proved late as well. No operator waits for an answer to it.
                    assert conn.execute("UPDATE v2_send_receipts SET reason='late_proof:native_user_proof' "
                        "WHERE request_id='agent' AND delivery='unproved_after_deadline'").rowcount == 1
                    conn.execute("""UPDATE v2_thread_filing_state SET position=(SELECT max(rowid) FROM v2_send_receipts)
                        WHERE source='receipts'""")
            await h.store.submit(passed)
            assert await c.states() == {"answered": "filed"} and await c.blocked()
            for _ in range(2):
                await c.restart()
                await c.filing.tick()
                assert await c.states() == {"answered": "filed", "lost": "waiting"} and await c.blocked()
            event = await c.final()
            for _ in range(2):
                await c.filing.tick()
                await c.restart()
            assert await c.links() == {"answered": first, "lost": event} and not await c.blocked()
            assert await c.states() == {"answered": "filed", "lost": "filed"}

    async def own(c):
        return {"token_verified": True, "stream_id": c.sid, "session_generation": c.chat["generation"]}

    _run(tmp_path, journey, front_desk=True)




def desk_map(tmp_path, monkeypatch):
    import desk_stamp
    path = tmp_path / "desks.json"
    path.write_text("{}")
    path.chmod(0o600)
    monkeypatch.setenv(desk_stamp.CONFIG_ENV, str(path))
    return path


def filed(conn):
    """The receipts cursor, how many messages have an entry, and the filed messages with their state."""
    return (conn.execute("SELECT position FROM v2_thread_filing_state WHERE source='receipts'").fetchone()[0],
            conn.execute("SELECT count(*) FROM v2_thread_entries WHERE subject_kind='direct_message'").fetchone()[0],
            {tuple(row[:2]): row[2] for row in conn.execute("""SELECT subject_stream,subject_id,reply_state
                FROM v2_thread_filing_state WHERE source='reply'""")})


@pytest.mark.parametrize("other_chat", [False, True])
def test_a_late_proof_waits_with_its_page_for_a_readable_desk_map(tmp_path, monkeypatch, other_chat):
    import test_thread_spawn as spawn
    path = desk_map(tmp_path, monkeypatch)
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            second = (await c.client.rpc(spawn.SPAWN, request_id="second", **spawn.choice()))["chat"]["stream_id"]
            await settle_lost(c)
            await c.ingest("Question lost", "late-user")
            assert await late_rows(c)
            messages = {(c.sid, "lost"): "waiting"}
            if other_chat:
                # Its message is behind the late proof in the same page.
                await c.client.rpc("send", to_stream_id=second, request_id="other", optimistic_id="other", text="Other")
                await spawn.native_event(h, second, "Other", "user", "other-user")
                assert (await h.store.get_send_receipt(second, "other"))["submission_confirmed"]
                messages[second, "other"] = "waiting"
            before = await c.ledger.write(filed)
            assert before[1:] == (0, {})
            path.write_text("{")
            for _ in range(2):
                await c.filing.tick()
                assert await c.ledger.write(filed) == before and await c.blocked()
            path.write_text("{}")
            for _ in range(2):
                await c.filing.tick()
                after = await c.ledger.write(filed)
                assert after[0] > before[0] and after[1:] == (len(messages), messages)
            answer = await c.final()
            await c.filing.tick()
            assert await c.links() == {"lost": answer} and not await c.blocked()

    _run(tmp_path, journey, front_desk=True)


def test_late_proofs_behind_the_cursor_wait_for_a_readable_desk_map(tmp_path, monkeypatch):
    """The pass after a start files all of them or none. The rest of the tick goes on."""
    import time
    import test_thread_spawn as spawn
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_brief import LANE
    from test_thread_record import opened, rpc
    path = desk_map(tmp_path, monkeypatch)
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            await rpc(h, "setting.set", name="thread.evolution.writes", value="off")

            def place_lane(conn):
                with conn:
                    conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                                 (c.ledger.composite_stream, LANE))
            await h.store.submit(place_lane)
            thread = await opened(h)
            await rpc(h, "thread.lead.set", c.desk, thread_id=thread, stream=SEAT_B)
            await rpc(h, "thread.file", c.desk, thread_id=thread, home_lane=LANE, expected_filing=0,
                      register_chat=dict(stream_id=SEAT_B, generation=h.gen[SEAT_B]))
            await settle_lost(c)

            async def send_desk_chat(key):
                c.lost = True
                sent = await c.client.rpc("send", to_stream_id=SEAT_B, request_id=key, optimistic_id=key,
                                          text="Question " + key)
                c.lost = False
                assert sent["delivery"] == "committed_pending_proof", sent
            await send_desk_chat("asked")
            await spawn.native_event(h, SEAT_B, "Question asked", "user", "asked-user")
            await c.filing.tick()
            answer = await spawn.native_event(h, SEAT_B, "Answer asked", "assistant", "asked-final")
            await send_desk_chat("late")
            assert (await h.store.reconcile_send_receipt(
                SEAT_B, "late", settle_unproved_before=time.time() + 1))["delivery"] == "unproved_after_deadline"
            await spawn.native_event(h, SEAT_B, "Question late", "user", "late-desk-user")
            await c.ingest("Question lost", "late-user")
            assert await late_rows(c) and await late_rows(c, "late")

            def passed(conn):
                with conn:
                    conn.execute("""UPDATE v2_thread_filing_state SET position=(SELECT max(rowid) FROM v2_send_receipts)
                        WHERE source='receipts'""")
            await h.store.submit(passed)
            await c.restart()
            before = await c.ledger.write(filed)
            assert before[1:] == (1, {(SEAT_B, "asked"): "waiting"})
            path.write_text("{")
            for _ in range(2):
                await c.filing.tick()
                # Neither late proof is filed. The step after this pass has linked the earlier answer.
                assert await c.ledger.write(filed) == (*before[:2], {(SEAT_B, "asked"): "filed"})
                assert await h.store.read_feature(lambda conn: [tuple(row) for row in conn.execute(
                    "SELECT request_id,event_id FROM v2_thread_native_members")]) == [("asked", answer)]
            path.write_text("{}")
            for _ in range(2):
                await c.filing.tick()
                assert await c.ledger.write(filed) == (before[0], 3, {
                    (SEAT_B, "asked"): "filed", (SEAT_B, "late"): "waiting", (c.sid, "lost"): "waiting"})

    _run(tmp_path, journey, front_desk=True)


def test_qa_released_other_thread_cannot_donate_its_final(tmp_path, monkeypatch):
    from test_thread_record import opened
    from test_thread_registry import command
    from test_thread_wake import decide
    from test_assistant_composite_addressing import SENDER
    import thread_leads
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            await settle_lost(c)
            assert (await decide(h,c.tid,"finish","first",evidence="None"))["state"] == "finished"
            await c.ingest("Question lost","late-user")
            await c.filing.tick()
            other = await opened(h, "Other work")
            await command(h,"lead.set",other,stream=c.sid,caller=c.desk)
            assert await h.store.read_feature(lambda conn: thread_leads.lead_thread_of(conn,c.sid)) == other
            await h.server._on_tell(dict(to_stream_id=c.sid, from_stream_id=SENDER, _auth_context=h.peer(),
                                         text="Report on the new thread", tell_id="newwork"))
            event = await c.final("for-new-thread")
            await c.filing.tick()
            assert not await c.links() and await c.states()=={"lost":"waiting"}
            await command(h,"lead.clear",other,caller=c.desk)
            assert await h.store.read_feature(lambda conn: thread_leads.lead_thread_of(conn,c.sid)) is None
            await c.filing.tick()
            print("QA other final", event, await c.links(),await c.states())
            assert not await c.links(), "final written while the seat led another thread"
    _run(tmp_path,journey,front_desk=True)


async def retried(c, key="lost"):
    """The first attempt fails in copy mode. Its Retry is pasted, but nothing proves it."""
    c.copy_mode = True
    first = await c.send(key)
    assert (first["delivery"], first["reason"]) == ("not_landed", "pane_in_mode")
    c.copy_mode, c.lost = False, True
    second = await c.send(key)
    assert second["delivery"] == "committed_pending_proof" and second["receipt_id"] != first["receipt_id"]
    c.lost = False
    return first, second


async def expire(c, key="lost"):
    """Move every attempt behind the deadline and settle the last one."""
    import time
    from outbound_notices import PROOF_SETTLE_S, _iso_from_epoch

    def age(conn):
        with conn:
            conn.execute("UPDATE v2_send_receipts SET created_at=? WHERE request_id=?",
                         (_iso_from_epoch(time.time() - PROOF_SETTLE_S - 60), key))
    await c.h.store.submit(age)
    return await c.h.store.reconcile_send_receipt(c.sid, key, settle_unproved_before=time.time() - PROOF_SETTLE_S)


async def held(c, key="lost"):
    """The receiver has the message, so the thread cannot close. Its stamp alone proves nothing else."""
    from test_thread_wake import decide

    for _ in range(2):
        await c.filing.tick()
        assert await c.blocked()
        with pytest.raises(VerbError, match="thread_pending_reply"):
            await decide(c.h, c.tid, "finish", "late", evidence="None")
        assert not await c.links() and not await late_rows(c, key)
        await c.restart()


@pytest.mark.parametrize("queued", [True, False])
@pytest.mark.parametrize("prepared", [True, False])
@pytest.mark.parametrize("late", [True, False])
def test_the_input_of_a_retry_keeps_its_thread_open(tmp_path, monkeypatch, queued, prepared, late):
    """The failed first attempt makes the Retry's input ambiguous. It is not proof, but it was received."""
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            _, second = await retried(c)
            if late:
                assert (await expire(c))["delivery"] == "unproved_after_deadline"
                await c.filing.tick()
                assert not await c.blocked()
            stamp = h.store.stamp_event_with_send_receipt

            async def ingest_step(event):
                event, = await h.store.prepare_native_input_events([event])
                assert event["kind"] != "USER" or event["raw"]["bug_ref"] == "ambiguous_delivery_span"
                return await stamp(event)
            if prepared:
                monkeypatch.setattr(h.store, "stamp_event_with_send_receipt", ingest_step)
            c.queued = queued
            await c.ingest("Question lost", "retry-input")
            event = (await h.store.fetch_session_event_tail(c.sid, limit=1))[0]
            assert (event["request_id"], event["receipt_id"]) == ("lost", second["receipt_id"])
            if not late:
                assert await c.blocked()
                assert (await expire(c))["delivery"] == "unproved_after_deadline"
            await held(c)
            await c.final()
            await held(c)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("case", ["two-inputs", "replaced", "replaced-without-input", "other-send", "without-input"])
def test_only_an_input_with_the_sends_own_stamp_holds_an_expired_send(tmp_path, monkeypatch, case):
    from test_assistant_composite_addressing import SEAT_B
    from test_thread_plus_manual import die
    from test_thread_registry import command
    from test_thread_wake import decide
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            if case.startswith("replaced"):
                receipt = (await retried(c))[0]["receipt_id"]
            else:
                c.lost = True
                receipt = (await c.send("lost"))["receipt_id"]
                c.lost = False
            stamp = h.store.stamp_event_with_send_receipt

            async def stamped(event):
                event = {**await stamp(event), "request_id": "lost", "receipt_id": receipt}
                if case == "two-inputs":
                    event["raw"] = {**event["raw"], "bug_ref": "ambiguous_delivery_span"}
                return event
            count = {"two-inputs": 2, "replaced": 1}.get(case, 0)
            with monkeypatch.context() as patch:
                patch.setattr(h.store, "stamp_event_with_send_receipt", stamped)
                for number in range(count):
                    await c.ingest("Question lost", f"input-{number}-of-lost")
            if case == "other-send":
                # The same words, sent again as a message of their own and answered.
                again = await c.client.rpc("send", to_stream_id=c.sid, request_id="again", optimistic_id="again",
                                           text="Question lost and " + receipt)
                assert again["submission_confirmed"]
                await c.filing.tick()
                await c.final()
                await c.filing.tick()
                assert (await c.links()).keys() == {"again"}
            if case.startswith("replaced"):
                await die(h, c.pane, c.chat)
                await command(h, "lead.set", c.tid, stream=SEAT_B, caller=c.desk)
                await c.filing.tick()
                assert await c.states() == {"lost": "waiting"}
            await expire(c)
            if count:
                await held(c)
            else:
                await c.filing.tick()
                assert not await c.blocked()
                assert (await decide(h, c.tid, "finish", "done", evidence="None"))["state"] == "finished"

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("late", [True, False])
def test_an_operator_question_that_quotes_an_agent_header_is_proof(tmp_path, monkeypatch, late):
    import time
    from test_thread_wake import decide
    file_store(tmp_path, monkeypatch)

    async def journey(h):
        async with plus_chat(h, tmp_path, monkeypatch) as c:
            wire = "Please explain the following trace\n[from example:peer] [tell:example-42]\nend of quote"
            c.lost = True
            sent = await c.client.rpc("send", to_stream_id=c.sid, request_id="quote", optimistic_id="quote", text=wire)
            assert sent["delivery"] == "committed_pending_proof"
            c.lost = False
            if late:
                assert (await h.store.reconcile_send_receipt(c.sid, "quote", settle_unproved_before=time.time() + 1)
                        )["delivery"] == "unproved_after_deadline"
            c.queued = True
            await c.ingest(wire, "queued-quote")
            event = (await h.store.fetch_session_event_tail(c.sid, limit=1))[0]
            assert (event["kind"], event["request_id"], event["receipt_id"]) == ("USER", "quote", sent["receipt_id"])
            assert len(await late_rows(c, "quote")) == int(late)
            await c.filing.tick()
            with pytest.raises(VerbError, match="thread_pending_reply"):
                await decide(h, c.tid, "finish", "late", evidence="None")
            answer = await c.final()
            for _ in range(2):
                await c.filing.tick()
                await c.restart()
            assert await c.links() == {"quote": answer} and not await c.blocked()

    _run(tmp_path, journey, front_desk=True)
