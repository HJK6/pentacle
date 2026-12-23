"""End-to-end coverage through the daemon's normal authenticated thread operations."""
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

            if case in {"declared", "subset", "undeclared", "delayed-filing"}:
                import test_thread_status_enforcement as status_tests
                await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
                await status_tests.enable(h)
                h.source = sid, chat["generation"]
                h.sessions.apply_live(sid, working=True)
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
            if case in {"declared", "subset", "undeclared", "delayed-filing"}:
                await status_tests.finish_turn(h)
            for _ in range(2):
                await filing.tick()
            states = await h.store.read_feature(lambda c: dict(c.execute("""SELECT subject_id,reply_state
                FROM v2_thread_filing_state WHERE source='reply' AND subject_stream=?""", (sid,))))
            if case == "late-proof":
                assert states["a"] == states["b"] == "waiting"
                return
            assert set(states) == ({"a"} if singleton else {"a", "b", "c"} if case == "late" else {"a", "b"})
            expected = {"single": ["a"], "legacy-link": ["a"], "delayed-filing": ["a"], "declared": ["a", "b"], "subset": ["a"],
                        "restart": ["a", "b"], "archive": ["a", "b"]}.get(case, [])
            assert sorted(k for k in states if states[k] == "filed") == expected
            if case in {"declared", "subset", "undeclared", "delayed-filing"}:
                import json
                notices = await status_tests.notice_rows(h)
                assert sorted(item["source"]["subject_id"] for row in notices
                              for item in json.loads(row["metadata"])["items"]) == expected
            if case in {"subset", "undeclared", "declared"}:
                import answer_notices
                from test_outbound_notices import _DelayedUserProof
                from test_thread_work_notice import queue
                due = await delegated.notices(h, answer_notices.DUE)
                assert {json.loads(n["metadata"])["subject"][2] for n in due} == {"a", "b"} - set(expected)
                assert len(due) == 2 - len(expected)
                monkeypatch.setattr(h.tmux, "paste", paste)
                proof = h.comms.submission_proof = _DelayedUserProof()
                for notice in due:
                    assert notice["recipient_stream_id"] == SEAT_A
                    assert "Question" not in notice["body"]
                    assert not await queue(h).deliver_now(notice["notice_id"])
                proof.landed = True
                for notice in due:
                    assert await queue(h).deliver_now(notice["notice_id"])
                await filing.tick()
                await queue(h).drain_once(kinds=[answer_notices.DUE], force=True)
                assert h.inputs_at(SEAT_A) == len(due)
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


def test_seventeen_status_claims(tmp_path, monkeypatch):
    from test_assistant_composite_addressing import SEAT_B
    import test_thread_status_enforcement as status_tests
    import thread_status as coverage

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        await rpc(h, "setting.set", name="thread.evolution.writes", value="off")
        sequence = await bind(h, identity)
        await status_tests.enable(h)
        inputs = [await save(h, identity, f"request-{i}") for i in range(17)]
        h.source = SEAT_B, h.gen[SEAT_B]
        h.sessions.apply_live(SEAT_B, working=True)
        await status_tests.provider_event(h, "USER", "real turn")
        group, = (await rpc(h, PENDING, seat(h), thread_id=identity))["reply_sets"]
        result = await rpc(h, ANSWER, seat(h), request_id="combined", reply_set=group["digest"],
                           **answer(inputs[0], sequence))
        notice, = await status_tests.notice_rows(h)
        import json
        assert len(json.loads(notice["metadata"])["items"]) == 17
        def read(conn):
            ids = {r[0] for r in conn.execute(f"SELECT subject_id FROM {coverage.TABLE} WHERE reminder_claim=?",
                                               (notice["notice_id"],))}
            keys = {r[0] for r in conn.execute("SELECT reply_to_message_id FROM v2_assistant_composite_publications WHERE event_id=?",
                                                (result["event_id"],))}
            return ids, keys
        claims, receipts = await h.store.read_feature(read)
        assert len(claims) == 17 and claims == receipts == set(group["members"])

        def downgrade(conn):
            import answer_notices
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                for old in (True, True, False):
                    answer_notices.quiesce(conn, h.ledger, downgrade=old)
                rows = conn.execute("SELECT * FROM v2_outbound_notices WHERE kind=?",
                                    (answer_notices.KIND,)).fetchall()
                assert sorted(len(json.loads(r["metadata"])["items"]) for r in rows) == [7, 10]
                assert all(answer_notices.notice_current(conn, h.ledger, r, *h.source) for r in rows)
                keys = [item["source"]["subject_id"] for r in rows for item in json.loads(r["metadata"])["items"]]
                assert len(keys) == 17 and set(keys) == claims

        await h.ledger.write(downgrade)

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


@pytest.mark.parametrize("case", ["alias", "voice", "send-now", "hidden", "revoked", "handoff", "fenced", "stage", "prefile", "retry", "old-floor", "lead-gap"])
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
            if case == "prefile":
                assert (await send("prefile"))["submission_confirmed"]
                from test_thread_wake import decide
                import thread_organization
                await rpc(h, "setting.set", name="thread.evolution.writes", value="on")
                for paired in (False, True):
                    assert await h.store.read_feature(lambda c: identity in thread_organization.unanswered(
                        c, ledger.composite_stream, "operator:fixture"), slow=paired)
                view = await rpc(h, "thread.list", view="open_attention", overview=True, include_context=True)
                assert identity in {row["thread_id"] for row in view["threads"]}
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
