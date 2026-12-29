"""Use the real protected home and thread record across direct promise phases."""

import json

import pytest

import test_send_semantics
from store import Store
import thread_home
import thread_tags
from test_advisor_rule_forward import input_row, operator
from test_assistant_composite_addressing import COMPOSITE_CHAT, SEAT_A, SEAT_B, _run
from test_thread_cutover import cutoff
from test_thread_direct import prepare
from test_thread_direct_home import seat
from test_thread_record import enable, rpc
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def test_installed_promise_producer(tmp_path, monkeypatch):
    from pathlib import Path
    from test_thread_publish_tags import run
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "test/e2e/lib"))
    from thread_promises_fixture import PromiseJourney

    async def body(h):
        fixture = PromiseJourney(h.composite)
        from _shared import operator_auth
        from types import SimpleNamespace
        registry = operator_auth.OperatorCredentialRegistry(tmp_path / "viewer.json")
        fixture.ledger.server = SimpleNamespace(operator_credential_registry=registry)
        credential, _ = registry.issue("pentacle-mobile")
        viewer = dict(operator_authenticated=True, operator_principal="operator:" + credential,
                      current_operator=lambda: "operator:" + credential, credential_id=credential, transport="v2",
                      operator_trusted=True, connection_client="pentacle-mobile")
        for phase in ("open", "due", "delay", "final"):
            state = await fixture.advance(phase)
            assert state["thread"] != fixture.home
            assert state["inventory"]["ids"] == [fixture.thread]
            assert state["inventory"]["count"] == 1
            from thread_promises_mobile import expectations, fresh_epoch
            from thread_promises_fixture import DENIALS, verify_read
            controls = dict(ping="connected", **dict.fromkeys(DENIALS, "scope_denied"))
            state["denied"] = {"pentacle-mobile": controls}
            options = expectations(state, phase, "America/Chicago")
            assert options["HOME_ROW"] and options["THREAD_MARKER"]
            with pytest.raises(RuntimeError):
                expectations(dict(state, denied={"pentacle-mobile":dict(controls, timeline="allowed")}),
                             phase, "America/Chicago")
            messages = []
            for verb, args in (("thread.list", dict(overview=True, include_context=True)),
                               ("thread.show", dict(thread_id=fixture.thread, include_context=True)),
                               ("timeline", dict(thread=fixture.thread, full=True)),
                               ("checkins", dict(home_stream_id=fixture.stream)),
                               ("checkins", dict(thread_id=fixture.thread))):
                owner = h.composite.owed if verb == "checkins" else fixture.ledger
                reply = await owner.request(verb, args, viewer)
                kind = verify_read(state, verb, args, reply)
                messages.append(dict(epoch=1, client="pentacle-mobile", kind=kind, valid=True, phase=phase))
                if verb == "thread.list":
                    for extra in (dict(count=2), dict(preview="Fixture home "), dict(matches=[fixture.home])):
                        with pytest.raises(AssertionError):
                            verify_read(state, verb, args, dict(reply, **extra))
            assert fresh_epoch(messages, 0, phase) == 1
            with pytest.raises(RuntimeError):
                fresh_epoch(messages, 0, "previous")
            for bad in (messages[1:], [*messages, dict(messages[0], valid=False)]):
                with pytest.raises(RuntimeError):
                    fresh_epoch(bad, 0, phase)
            with pytest.raises(RuntimeError):
                fresh_epoch(messages, 1, phase)
            assert state["history"]["home"][-1] == state["receipts"]["home"]
            assert state["history"]["thread"][-1] == state["receipts"]["thread"]
            if phase == "due":
                assert state["handoff"]["delivered"] == 2
                assert state["handoff"]["previous"] != state["handoff"]["current"]
                assert state["handoff"]["repeated"] == 0
            for receipt in state["receipts"].values():
                assert receipt["publication_key"] and receipt["event_id"] and receipt["created_at"]
            assert bool(state["receipts"]["home"]["when"]) == (phase != "final")
        assert len(await h.answers()) == 3
        records = await h.store.submit(lambda c: c.execute(
            "SELECT count(*) FROM v2_assistant_composite_publications WHERE stream_id=?",
            ("thread:" + fixture.thread,)).fetchone()[0])
        assert records == 3
    run(tmp_path, body)


def test_legacy_proactive_receipt_on_protected_alias_with_history_off(tmp_path, monkeypatch):
    """A historic receipt belongs to its proven owner even when fresh writes to that alias are forbidden."""
    from test_assistant_home_protection import _landed

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "aliases.db")))
    monkeypatch.delenv("PENTACLE_THREAD_PROMISES_ENABLED", raising=False)

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        await h.store.put(thread_tags.HOME_ROUTE, "off")
        await h.store.put(thread_tags.ENFORCE, "off")  # Legacy exchange before protected Home.
        h.composite.dispatch = _landed
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices, operator(h, devices[0][1]) as peer, seat(h, SEAT_A) as desk:
            common = dict(stream_id=COMPOSITE_CHAT, thread_home_v2=True)
            await peer.rpc("send", **common, msg_id="earlier", message="Earlier exchange")
            await h.composite._run_worker()
            route = await input_row(h, "earlier")
            alias = json.loads(route["route_json"])["home_thread_id"]
            final_key = "publish:" + route["dispatch_id"]
            final = await desk("assistant.publish", request_id=final_key, composite_stream_id=COMPOSITE_CHAT,
                               dispatch_id=route["dispatch_id"], reply_to_message_id="earlier",
                               publish_kind="prose", response_state="final", message="Earlier reply", owes="none")
            assert final.get("event_id"), final
            due = "2090-01-01T10:00:00Z"
            note = dict(composite_stream_id=COMPOSITE_CHAT, publish_kind="prose", note_type="result",
                        message="Update by " + due, tags=["thread:" + alias], ref="message:earlier",
                        owes="Send the link", owes_due=due)
            opened = await desk("assistant.publish", request_id="legacy-note", **note)
            assert opened.get("owed_id"), opened
            await h.store.put(thread_tags.HOME_ROUTE, "on")
            # This receipt predates close checks. A checked finish would add a separate filing duty to the migration.
            await h.store.put(thread_tags.CLOSE_CHECK, "off")
            current = await peer.rpc("thread_ledger.thread.show", thread_id=alias)
            finished = await peer.rpc("thread_ledger.thread.finish", thread_id=alias,
                                      expected_revision=current["revision"], reason="Earlier exchange complete",
                                      evidence="publication:" + final_key)
            assert finished.get("state") == "finished", finished
            await h.store.put(thread_tags.CLOSE_CHECK, "on")
            assert (await peer.rpc("send", **common, msg_id="latest", message="Current exchange"))["receipt_id"]
            owner = json.loads((await input_row(h, "latest"))["route_json"])["home_thread_id"]
            assert owner != alias
            enabled = await peer.rpc("thread_ledger.setting.set", name=thread_tags.PROTECTED_HOME, value="on")
            assert enabled.get("value") == "on", enabled
            assert thread_home.SHARED_HISTORY_CAPABILITY not in h.composite.project_session({})["capabilities"]
            oid = opened["owed_id"]
            args = dict(home_thread_id=owner, mapping={oid: dict(opening="legacy-note", publication="legacy-note",
                                                                due=due, thread_id=owner)})
            wrong = dict(args["mapping"][oid], thread_id=alias)
            denied = await desk("assistant.owed.reconcile", home_thread_id=owner, mapping={oid: wrong})
            assert denied.get("blocked") == [oid], denied
            def strict(conn, value):
                with conn:
                    conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES('assistant.strict_publication.enabled',?)", (value,))
            await h.store.submit(lambda c: strict(c, "off"))
            refused = await desk("assistant.owed.reconcile", **args)
            assert refused.get("error_code"), refused
            await h.store.submit(lambda c: strict(c, "on"))
            preview = await desk("assistant.owed.reconcile", **args)
            assert preview.get("blocked") == [], preview
            receipt = await desk("assistant.owed.reconcile", **args, apply_digest=preview["digest"])
            assert receipt.get("imported") == [oid], receipt
            markers = await peer.rpc("assistant.owed.checkins", home_stream_id=COMPOSITE_CHAT)
            assert [r["publication_key"] for r in markers["checkins"]] == ["legacy-note"]
            from pathlib import Path
            monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "test/e2e/lib"))
            from thread_promises_fixture import denied_clients
            denials = await denied_clients(h.server, tmp_path / "ops.json", COMPOSITE_CHAT, alias, owner)
            assert set(denials) == {"pentacle", "pentacle-mobile"}
            monkeypatch.setenv("PENTACLE_THREAD_PROMISES_ENABLED", "1")
            await h.store.submit(lambda c: strict(c, "off"))
            pause = dict(note, tags=["thread:" + owner], owes="Update", owes_due="+1h")
            refused = await desk("assistant.publish", request_id="disabled-strict", **pause)
            assert refused.get("error_code") == "thread_promise_cutover_required", refused
            await h.store.submit(lambda c: strict(c, "on"))
            assert (await desk("assistant.publish", request_id="fresh-alias", **note)).get("error_code")
            assert await h.store.read_feature(lambda c: thread_home.publication_home(c, COMPOSITE_CHAT, alias)) is None

    _run(tmp_path, journey, front_desk=True)



@pytest.mark.parametrize("keep_open", [True, False])
def test_registered_chat_return_keeps_thread_receipts_out_of_personal_history(tmp_path, monkeypatch, keep_open):
    from test_thread_answer import seat as seat_auth
    from test_thread_brief import LANE
    from test_thread_direct import install_transcript
    from test_thread_record import opened
    from test_thread_spawn import SPAWN, SpawnCtl, _TokenTmux, _native_machine, choice

    class NativePane(_TokenTmux):
        async def capture(self, name):
            return "❯\n⏵⏵ bypass permissions"

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PENTACLE_THREAD_PROMISES_ENABLED", raising=False)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "registered.db")))

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        pane = NativePane()
        ctl = SpawnCtl(h.store, h.sessions, tmux=pane, machine=_native_machine(tmp_path))
        monkeypatch.setattr(h.server, "spawnctl", ctl)
        await enable(h)
        await cutoff(h)
        await rpc(h, "setting.set", name=thread_tags.LEAD_PUBLISH_MODE, value="reply")
        await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on")
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as (_, (_, phone)), operator(h, phone) as client:
            saved = await client.rpc("send", stream_id=COMPOSITE_CHAT, msg_id="private", message="Separate",
                                     thread_home_v2=True)
            assert saved["receipt_id"]
            home = json.loads((await input_row(h, "private"))["route_json"])["home_thread_id"]
            async with seat(h, SEAT_A) as desk:
                preview = await desk("assistant.owed.reconcile", home_thread_id=home)
                imported = await desk("assistant.owed.reconcile", home_thread_id=home, apply_digest=preview["digest"])
                assert imported.get("imported") == [], imported
            monkeypatch.setenv("PENTACLE_THREAD_PROMISES_ENABLED", "1")

            def place_lane(conn):
                with conn:
                    conn.execute("UPDATE v2_assistant_composite_lanes SET stream_id=? WHERE lane_id=?",
                                 (h.ledger.composite_stream, LANE))

            await h.store.submit(place_lane)
            desk = seat_auth(h, SEAT_A)
            thread = await opened(h)
            chat = dict(stream_id=SEAT_B, generation=h.gen[SEAT_B])
            await rpc(h, "thread.lead.set", desk, thread_id=thread, stream=SEAT_B)
            await rpc(h, "thread.file", desk, thread_id=thread, register_chat=chat,
                      home_lane=LANE, expected_filing=0)
            fields = dict(thread_id=thread, key="check", message="The build link will follow.",
                          owes="Send link", owes_due="+1h")
            author = seat_auth(h, SEAT_B)
            first = await h.ledger.request("thread.post", fields, author)
            assert (await h.ledger.request("thread.post", fields, author))["duplicate"]
            oid = first["owed_id"]
            shown = await client.rpc("thread_ledger.thread.show", thread_id=thread, include_context=True)
            assert [r["publication_key"] for r in shown["promise_receipts"]] == [first["publication_key"]]

            install_transcript(h, monkeypatch)
            spawned = await client.rpc(SPAWN, request_id="replacement", **choice())
            successor = spawned["chat"]
            await rpc(h, "thread.lead.clear", desk, thread_id=spawned["thread_id"])
            await rpc(h, "thread.lead.set", desk, thread_id=thread, stream=successor["stream_id"])
            replacement = dict(token_verified=True, stream_id=successor["stream_id"],
                               session_generation=successor["generation"])
            inherited = await h.ledger.request("thread.show", dict(thread_id=thread), replacement)
            assert inherited["promises"][0]["owed_id"] == oid
            delay = await h.ledger.request("thread.post", dict(
                thread_id=thread, key="delay", message="Build validation is still running.",
                updates=oid, expected_revision=1, owes_due="+1h"), replacement)
            written = [first, delay]
            if not keep_open:
                closure = await h.ledger.request("thread.post", dict(
                    thread_id=thread, key="result", message="The validated build is ready.",
                    closes=[oid], expected_revision=2), replacement)
                written.append(closure)
            await rpc(h, "thread.lead.set", desk, thread_id=thread, stream=SEAT_B)
            view = await client.rpc("thread_ledger.thread.show", thread_id=thread, include_context=True)
            assert view["chat"] == chat
            expected = [r["publication_key"] for r in written]
            assert [r["publication_key"] for r in view["promise_receipts"]] == expected
            assert first["next_check_in"] in view["promise_receipts"][0]["text"]
            assert delay["next_check_in"] in view["promise_receipts"][1]["text"]
            assert home not in json.dumps(view)
            for stream in (SEAT_B, successor["stream_id"], COMPOSITE_CHAT):
                history = await client.rpc("request_stream_events", stream_id=stream)
                assert not {e.get("message_id") for e in history["events"]}.intersection(
                    "publication:" + key for key in expected)
            timeline = await client.rpc("thread_ledger.timeline", thread=thread, full=True)
            assert [r["subject_id"] for r in timeline["entries"] if r["subject_id"] in expected] == expected[::-1]
            assert "promise_receipts" not in await h.ledger.request(
                "thread.show", dict(thread_id=thread, include_context=True), author)
            from assistant_owed import instant
            h.composite.owed.clock = lambda: instant(delay["next_check_in"]).timestamp()
            markers = await client.rpc("assistant.owed.checkins", thread_id=thread)
            assert markers["checkins"] == ([dict(publication_key=delay["publication_key"],
                                                   due_at=delay["next_check_in"], overdue=True)] if keep_open else [])

    _run(tmp_path, journey, front_desk=True)


def test_separate_home_post_and_delay_replay_after_the_original_time(tmp_path, monkeypatch):
    import assistant_owed
    from test_assistant_home_protection import _landed
    from test_thread_promise_refusals import new_home_input

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PENTACLE_THREAD_PROMISES_ENABLED", raising=False)

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        await cutoff(h)
        await rpc(h, "setting.set", name=thread_tags.PROTECTED_HOME, value="on")
        await h.store.put(thread_tags.HOME_ROUTE, "on")
        h.composite.dispatch = _landed
        monkeypatch.setattr(h.composite, "_wake_worker", lambda: None)
        async with clients(h, tmp_path) as devices, seat(h, SEAT_A) as desk:
            dispatch = await new_home_input(h, devices, "pending-home")
            origin = await input_row(h, "pending-home")
            home = json.loads(origin["route_json"])["home_thread_id"]
            classified = await desk("assistant.classify", dispatch_id=dispatch, request_id="classify:" + dispatch,
                                    inputs={"pending-home": {"tags": ["thread:" + home], "places": []}})
            assert classified.get("status") == "committed", classified
            preview = await desk("assistant.owed.reconcile", home_thread_id=home)
            assert (await desk("assistant.owed.reconcile", home_thread_id=home,
                               apply_digest=preview["digest"]))["imported"] == []
            monkeypatch.setenv("PENTACLE_THREAD_PROMISES_ENABLED", "1")
            note = dict(composite_stream_id=COMPOSITE_CHAT, publish_kind="prose", note_type="result",
                        tags=["thread:" + home])
            opening = dict(note, request_id="new-follow-up", ref="message:pending-home",
                           message="I will send the link when it ships.", owes="Send link")
            for source in ("pending-home", dispatch, "no-such-input"):
                refused = await desk("assistant.publish", **dict(opening, ref="message:" + source), owes_due="+1h")
                code = "assistant_publish_ref_not_found" if source == "no-such-input" else "home_work_requires_thread"
                assert refused.get("error_code") == code, refused
            assert not await h.store.submit(lambda c: c.execute("""SELECT 1 FROM v2_assistant_composite_publications
                WHERE publication_key='new-follow-up' UNION ALL SELECT 1 FROM v2_assistant_owed""").fetchone())
            # Preserve timing and replay checks for a promise admitted under the old policy.
            await h.store.put(thread_tags.HOME_ROUTE, "off")
            for when in (None, "+0m", "when it ships", "2000-01-01T00:00Z", "2099-01-01T00:00"):
                result = await desk("assistant.publish", **opening, owes_due=when)
                assert result["error_code"] == "assistant_owed_due_invalid", result
            opened = await desk("assistant.publish", **opening, owes_due="+1h")
            assert opened["revision"] == 1
            await h.store.put(thread_tags.HOME_ROUTE, "on")
            deadline = opened["next_check_in"]
            oid = opened["owed_id"]
            stamp = assistant_owed.stamp
            with monkeypatch.context() as expired:
                expired.setattr(assistant_owed, "stamp",
                                lambda at=None: stamp(assistant_owed.instant(deadline).timestamp() + 1 if at is None else at))
                replay = await desk("assistant.publish", **opening, owes_due="+1h")
                assert replay["duplicate"] and replay["next_check_in"] == deadline
                assert replay["owed_id"] == oid and replay["event_id"] == opened["event_id"]
            delay = dict(note, request_id="delay", ref="owed:" + oid, message="Build checks need more time.",
                         updates=oid, expected_revision=1)
            for when in (None, "+0m", "later", "2000-01-01T00:00Z", "2099-01-01T00:00"):
                result = await desk("assistant.publish", **delay, owes_due=when)
                assert result["error_code"] == "assistant_owed_due_invalid", result
            postponed = await desk("assistant.publish", **delay, owes_due="+3h")
            assert postponed["revision"] == 2
            assert (await desk("assistant.publish", **delay, owes_due="+3h"))["duplicate"]
            answer = dict(composite_stream_id=COMPOSITE_CHAT, request_id="publish:" + dispatch, dispatch_id=dispatch,
                          reply_to_message_id="pending-home", publish_kind="prose", response_state="final",
                          message="Here is the answer.")
            saved = await input_row(h, "pending-home")
            assert saved["answered_by_event_id"] is None
            assert (await desk("assistant.publish", **answer)).get("event_id")
            final = dict(note, request_id="result", ref="owed:" + oid, message="The validated link is ready.",
                         closes=[oid], expected_revision=2)
            closed = await desk("assistant.publish", **final)
            assert closed["closed_owed_ids"] == [oid]
            assert (await desk("assistant.publish", **final))["event_id"] == closed["event_id"]

    _run(tmp_path, journey, front_desk=True)
