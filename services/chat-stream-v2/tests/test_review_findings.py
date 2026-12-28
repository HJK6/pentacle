"""Finding intake and verification through authenticated recurring commands."""
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from test_recurring_fd_authority import fd_harness, B
from test_recurring_retirement import C
from test_review_runs import enrolled, history
from window_schedule import _iso


async def invoke(h, rid, action="findings", actor=B, request=None, **data):
    return await h.rpc("review", actor, recurring_id=rid, action=action,
                       request_id=request or str(uuid.uuid4()), data=data)


async def observation(h, rid, *, items=None, accepted=None):
    """Supply accepted-report evidence at the existing scheduler's transaction boundary."""
    import review_runs
    now = _iso(datetime.now(timezone.utc))
    if items is None:
        items = [dict(key="correction", summary="Incorrect count", evidence="source row")]
    def write(c):
        config = review_runs.policy(c, rid)
        run_id = review_runs.record(c, config, 1, now, now, manual_key=str(uuid.uuid4()))
        run = review_runs.one(c, "SELECT * FROM review_runs WHERE run=?", run_id)
        detail = dict(run=run_id, previous=config["position"], position=run_id,
                      checked=["changes"], missing=[], clean=not items, items=items)
        report = dict(report_id=str(uuid.uuid4()), status="done",
                      details=json.dumps(dict(review=detail)), ingested_at=now,
                      created_at=datetime.fromisoformat(accepted or now).timestamp())
        c.execute("""INSERT INTO v2_reports(report_id,from_stream_id,status,details,ingested_at,created_at)
            VALUES(?,?,'done',?,?,?)""", (report["report_id"], "fixture-node:" + run_id,report["details"],report["ingested_at"],report["created_at"]))
        c.execute("UPDATE review_runs SET report=?,started=?,state='running' WHERE run=?",
                  (report["report_id"], now, run_id))
        run["started"] = now
        review_runs.accept(c, run, report, now)
        c.commit()
        return run_id
    return await h.store.submit(write)


def test_decision_verification_and_desk_change(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            run_id = await observation(h, rid)
            listing = await invoke(h, rid)
            assert listing["type"] == "schedule.recurring.review.ok", listing
            first, = listing["findings"]
            assert first["state"] == "open" and first["run"] == run_id
            key = first["finding"]
            request = str(uuid.uuid4())
            data = dict(finding=key, revision=1, evidence="desk decision",
                        owner="reviewer", objective="Confirm corrected count",
                        due=_iso(datetime.now(timezone.utc) + timedelta(days=1)))
            accepted = await invoke(h, rid, "accept", request=request, **data)
            assert accepted["revision"] == 2
            assert await invoke(h, rid, "accept", request=request, **data) == accepted
            assert (await invoke(h, rid, "accept", request=request,
                                 **dict(data, owner="other")))["error_code"] == "request_id_conflict"
            assert (await invoke(h, rid, "accept", **data))["error_code"] == "generation_conflict"
            await h.bind(B, C)
            assert (await invoke(h, rid))["error_code"] == "not_authorized"
            assert (await invoke(h, rid, finding=key))["error_code"] == "not_authorized"
            assert (await invoke(h, rid, "dismiss", finding=key, revision=2, evidence="old desk",
                                 reason="withdraw"))["error_code"] == "not_authorized"
            failed = await invoke(h, rid, "verify", C, finding=key, revision=2, passed=False,
                                  evidence="count still off", due=data["due"], next_action="Recount")
            assert failed["state"] == "accepted"
            for used in ("desk decision", "count still off", "source row"):
                assert (await invoke(h, rid, "verify", C, finding=key, revision=3,
                                     passed=True, evidence=used))["error_code"] == "invalid_transition"
            resolved = await invoke(h, rid, "verify", C, finding=key, revision=3, passed=True,
                                    evidence="second count matches")
            assert resolved["state"] == "resolved"
            assert not (await invoke(h, rid, actor=C))["findings"]
            await observation(h, rid, items=[dict(key="again", summary="wrong count", evidence="new row", prior=key)])
            detail = await invoke(h, rid, actor=C, finding=key)
            assert len(detail["observations"]) == 2
            assert detail["finding"]["state"] == "resolved"
            reopened = await invoke(h, rid, "reopen", C, finding=key, revision=4, evidence="regression confirmed")
            assert reopened["state"] == "open"
    asyncio.run(go())


def test_only_fresh_review_keys_require_authorization(tmp_path):
    from test_assistant_owed import ROOT, note
    from test_thread_registry import configure, command, run, auth
    async def body(h):
        await configure(h)
        await h.route("reference")
        identity = (await command(h, "open", caller=auth(h), title="Review"))["thread_id"]
        async def publish(key):
            msg = note(h, key, ref="message:reference", tags=["thread:" + identity])
            return await h.composite.publish(msg, actor_stream_id=ROOT)
        ordinary = await publish("ordinary")
        with pytest.raises(ValueError, match="review_publication_refused"):
            await publish("loop-review:unknown")
        assert len(await h.answers()) == 1
        def proof(c, *args):
            assert c.in_transaction
        h.store.review_publication_guard = proof
        prior = await publish("loop-review:prior")
        h.store.review_publication_guard = None
        assert (await publish("loop-review:prior"))["event_id"] == prior["event_id"]
        assert (await publish("ordinary"))["event_id"] == ordinary["event_id"]
        assert len(await h.answers()) == 2
    run(tmp_path, body)


async def public_review(h):
    from test_recurring_schedule import operator_message
    from test_thread_publish_tags import prepare_ledger
    from test_thread_registry import configure, OPERATOR
    import thread_tags
    await h.composite.ensure_projection()
    await prepare_ledger(h)
    await configure(h)
    h.surface.review_composite = h.composite
    from test_recurring_fd_authority import foreign, REASON
    rid = await foreign(h, parent="assistant", account="first")
    await h.rpc("update", recurring_id=rid, account="second", reason=REASON)
    await h.surface.initialize_reviews()
    # Begin with an operator-authorized review at a clean boundary.
    async def change(action, **fields):
        return await h.surface.recurring_review(operator_message("schedule.recurring.review",
            recurring_id=rid, action=action, data=fields))
    async def set_state(action):
        return await getattr(h.surface, "recurring_" + action)(
            operator_message("schedule.recurring." + action, recurring_id=rid))
    await set_state("pause")
    await change("enroll", position="first", checks=["changes"], evidence="review scope",
                 audience="operator", composite=h.composite.config.stream_id)
    await set_state("resume")
    for setting in (thread_tags.LEGACY_CUTOFF, thread_tags.APPEND_V2, thread_tags.PROTECTED_HOME):
        await h.ledger.request("setting.set", {"name": setting, "value": "on"}, OPERATOR)
    await change("grant", enabled=True, evidence="fixture authorization", composite=h.composite.config.stream_id)
    return rid, change


async def home(h):
    import thread_home
    import thread_tags
    from test_thread_registry import OPERATOR

    await h.ledger.request("setting.set", {"name": thread_tags.PROTECTED_HOME, "value": "on"}, OPERATOR)

    def existing(c):
        c.execute("BEGIN IMMEDIATE")
        identity = thread_home.admit(c, h.ledger, h.composite.config.stream_id,
                                     "operator:fixture", "fixture-open")
        c.execute("""INSERT INTO v2_assistant_home_reviewed_opens
            SELECT thread_id,sequence,'fixture-census' FROM v2_thread_events WHERE thread_id=?""", (identity,))
        c.commit()
        return identity
    return await h.store.submit(existing)


def ask(item, text="Approve the correction?", hours=1):
    return dict(finding=item["finding"], revision=item["revision"], question=text,
                evidence="Row B has two entries", due=_iso(datetime.now(timezone.utc) + timedelta(hours=hours)))


async def publication_counts(h):
    return await h.store.read_feature(lambda c: tuple(c.execute("SELECT count(*) FROM " + table).fetchone()[0]
        for table in ("v2_threads","v2_assistant_composite_publications","v2_thread_tags","session_event_tail")))


def test_verified_work_link_and_no_repeat_notification(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            await observation(h, rid)
            item, = (await invoke(h, rid))["findings"]
            key = item["finding"]
            due = _iso(datetime.now(timezone.utc)+timedelta(hours=3))
            await invoke(h, rid, "accept", finding=key, revision=1, objective="measure", owner="desk",
                         evidence="decision", due=due)
            work = "spec_project__repair"
            assert (await invoke(h, rid, "link", finding=key, revision=2, work=work,
                                 evidence="reserved"))["work"] == work
            assert (await invoke(h, rid, "verify", finding=key, revision=3,
                                 evidence="shipped", passed=True))["error_code"] == "invalid_transition"
            # Simulate an interruption after work creation but before linking the reserved ID.
            workdir = tmp_path / work
            workdir.mkdir()
            (workdir / "spec.md").write_text(work)
            await h.surface.initialize_reviews()
            assert (await invoke(h, rid, finding=key))["finding"]["work"] == workdir.name
            assert (await invoke(h, rid, "link", finding=key, revision=3, work=work+"2",
                                 evidence="another"))["error_code"] == "invalid_transition"
            await invoke(h, rid, "link", finding=key, revision=3, work=work, evidence="created", proof="commit")
            for ref in ("decision","reserved","created","commit"):
                assert (await invoke(h,rid,"verify",finding=key,revision=4,
                                     evidence=ref,passed=True))["error_code"] == "invalid_transition"
            await observation(h, rid, items=[dict(key="again", prior=key, summary="wrong", evidence="still wrong")])
            assert len((await invoke(h, rid))["findings"]) == 1
            assert (await invoke(h, rid, "dismiss", finding=key, revision=4, evidence="desk",
                                 reason="out of scope"))["work"] == work
            await observation(h, rid, items=[dict(key="repeat", prior=key, summary="wrong", evidence="again")])
            assert not (await invoke(h, rid))["findings"]
            assert all(not row["due"] for row in (await history(h,rid))["issues"])
    asyncio.run(go())


@pytest.mark.retired_evolution_path
def test_housekeeping_fixture_remains_read_only(tmp_path):
    """A proposed review consumer. Seen and protected context belong to its client."""
    from test_thread_filing import run_with_questions, seed_question
    from test_thread_lifecycle import decision
    from test_thread_organization import lanes, LANE
    from test_thread_registry import command, configure, opened, tag, OPERATOR
    from test_assistant_owed import ROOT, reply, owed

    async def go(h, db):
        await configure(h)
        await h.store.submit(lanes)
        async def answered(i):
            tid = await opened(h, "One-off " + str(i))
            route = await h.route("query-" + str(i))
            await tag(h, "query-" + str(i), tid)
            await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
            return tid

        eligible = {await answered(i) for i in range(100)}
        protected = {kind: await answered(kind) for kind in (
            "pending", "unread", "lane", "due", "deferred", "private", "desk", "promise")}
        seed_question(db, "waiting", producer=ROOT)
        await h.ledger.request("tag.add", {"subject":"question:waiting", "tag":"thread:"+protected["pending"]}, OPERATOR)
        await command(h, "file", protected["lane"], home_lane=LANE, expected_filing=0)
        await decision(h, "defer", protected["deferred"], "deferred", due_at="2099-01-01T00:00:00Z")
        await owed(h, "open", label="Check later", message_id="query-promise")
        # The client supplies read state, visibility and active-work protection.
        blocked = {protected[k] for k in ("unread", "lane", "due", "private", "desk")}
        seen = eligible | set(protected.values()) - {protected["unread"]}
        async def inspect():
            return {item["thread_id"] for item in (await command(h, "review"))["settled"]
                    if item["thread_id"] in seen and item["thread_id"] not in blocked}
        before = await h.store.submit(lambda c: c.total_changes)
        for _ in range(30):
            assert await inspect() == eligible
        assert await h.store.submit(lambda c: c.total_changes) == before
        (tmp_path / "sample").write_text(min(eligible))
        raced = min(eligible)
        await h.route("new-input")
        await tag(h, "new-input", raced)
        assert await inspect() == eligible - {raced}
        assert len((await command(h, "list"))["threads"]) == 108
    run_with_questions(tmp_path, go)

    async def replay_scan():
        # Feed one eligible ID to the consumer in a different store. The
        # original ledger must never receive finding writes.
        replay = tmp_path / "replay"
        replay.mkdir()
        async with fd_harness(replay) as h:
            rid = await enrolled(h)
            item = dict(key="thread", summary="Review settled thread", evidence=(tmp_path / "sample").read_text())
            await observation(h, rid, items=[item])
            finding, = (await invoke(h, rid))["findings"]
            await observation(h, rid, items=[dict(item, prior=finding["finding"])])
            await h.surface.reconcile_reviews()
            assert len((await invoke(h, rid))["findings"]) == 1
            assert len((await invoke(h, rid, finding=finding["finding"]))["observations"]) == 2
            assert await h.store.read_feature(lambda c: c.execute(
                "SELECT count(*) FROM v2_outbound_notices WHERE kind='review_due'").fetchone()[0]) == 1
    asyncio.run(replay_scan())


def test_cross_scope_link_and_replay_rejected_atomically(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            first = await enrolled(h)
            await observation(h, first)
            prior, = (await invoke(h, first))["findings"]
            from test_recurring_retirement import OTHER
            await h.open(OTHER)
            second = await enrolled(h)
            await observation(h, second, items=[
                dict(key="one", summary="new", evidence="one"),
                dict(key="two", summary="foreign", evidence="two", prior=prior["finding"])])
            assert not (await invoke(h, second))["findings"]
            info = await history(h, second)
            assert info["config"]["position"] == "first"
            assert info["runs"][0]["reason"] == "invalid_report_scope"
            assert (await invoke(h, second, finding=prior["finding"]))["error_code"] == "not_found"
            assert (await invoke(h, first, "publish", run=prior["run"]))["error_code"] == "not_authorized"
    asyncio.run(go())


async def inaccessible_home(h, target, race, survivor):
    """An ordinary lifecycle command is refused. Model an invalid persisted state separately."""
    import thread_lifecycle
    import thread_registry
    from test_thread_registry import command

    operation = {"finish": "finished", "merge": "merged", "defer": "parked"}[race]
    fields = {"finish": {"evidence": "completed"},
              "defer": {"due_at": "2099-01-01T00:00:00Z", "retains_staffing": True},
              "merge": {"survivor_id": survivor}}[race]
    revision = await h.store.read_feature(lambda c: c.execute(
        "SELECT max(sequence) FROM v2_thread_events WHERE thread_id=?", (target,)).fetchone()[0])
    if survivor:
        alternative = await command(h, "show", survivor)
        assert alternative["state"] == "open"
        fields["expected_survivor_revision"] = alternative["revision"]
    with pytest.raises(ValueError, match="thread_not_found"):
        await command(h, race, target, request_id=race, expected_revision=revision,
                      reason="Operator decision", **fields)

    def inject(c):
        with c:
            seq = c.execute("""INSERT INTO v2_thread_events(thread_id,operation,actor,created_at)
                VALUES (?,?,'operator:fixture',?)""", (target, operation, _iso(datetime.now(timezone.utc)))).lastrowid
            c.execute("INSERT INTO v2_thread_lifecycle_events(sequence,decision_json,survivor_id) VALUES(?,?,?)",
                      (seq, json.dumps(dict(action="thread." + race, **fields)), survivor))
            if survivor:
                assert thread_registry.canonical_thread_id(c, target) == survivor
            if race == "defer":
                assert thread_lifecycle.scheduled_deferral(c, target)
            return seq
    return await h.store.submit(inject)


@pytest.mark.parametrize("race", ["finish", "defer", "merge", "audience", "enrollment", "desk", "grant", "cutoff"])
def test_publication_revalidates_at_commit(tmp_path, monkeypatch, race):
    import thread_tags
    from test_thread_registry import OPERATOR, opened

    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, change = await public_review(h)
                target = await home(h)
                survivor = await opened(h, "Eligible alternative") if race == "merge" else None
                await observation(h, rid)
                item, = (await invoke(h, rid))["findings"]
                data = ask(item)
                before = await publication_counts(h)
                commit = h.store.commit_attachment_publication
                stream = h.composite.config.stream_id
                current = C if race == "desk" else B
                hit = []
                injected = None

                async def cutoff(value):
                    await h.ledger.request("setting.set", {"name": thread_tags.LEGACY_CUTOFF, "value": value}, OPERATOR)

                async def intervene(*args):
                    nonlocal injected
                    if race in ("finish", "merge", "defer"):
                        injected = await inaccessible_home(h, target, race, survivor)
                    elif race == "audience":
                        patch.setattr(h.ledger, "public_append_standing_checker",
                                      lambda c, identity: identity == target, raising=False)
                    elif race == "desk":
                        await h.bind(B, C)
                    elif race == "grant":
                        await change("grant", enabled=False, composite=stream, evidence="revoked")
                    elif race == "enrollment":
                        await h.write_fixture("UPDATE review_rules SET enabled=0")
                    else:
                        await cutoff("off")
                    hit.append(True)
                    return await commit(*args)

                with monkeypatch.context() as patch:
                    patch.setattr(h.store, "commit_attachment_publication", intervene)
                    reply = await asyncio.wait_for(invoke(h, rid, "publish", **data), 6)
                assert hit == [True] and reply["type"].endswith(".error"), reply
                pending, = (await invoke(h, rid, actor=current))["pending"]
                key = pending["publication"]
                assert pending["receipt"] is None and pending["target"] == target
                assert pending["message"] == data["question"] + "\n\n" + data["evidence"]
                if survivor:
                    # Neither following the survivor nor trying another thread is permitted.
                    assert (await invoke(h, rid, "publish", **data))["type"].endswith(".error")
                if race == "desk":
                    assert (await invoke(h, rid, "publish", **data))["error_code"] == "not_authorized"
                for _ in range(2):
                    await h.surface.reconcile_reviews()
                assert (await publication_counts(h))[:3] == before[:3]

                async def raw_events():
                    return await h.store.read_feature(lambda c: c.execute(
                        "SELECT count(*) FROM session_event_tail WHERE json_extract(event_json,'$.text')=?",
                        (pending["message"],)).fetchone()[0])
                assert await raw_events() == 0
                retained, = (await invoke(h, rid, actor=current))["pending"]
                assert retained == pending
                notices = await h.store.read_feature(lambda c: [tuple(r) for r in c.execute(
                    """SELECT recipient_stream_id,json_extract(metadata,'$.recipient_generation')
                        FROM v2_outbound_notices WHERE kind='review_due' AND episode_id=?""", ("output-" + key,))])
                assert notices == [(current, h.rows[current]["session_generation"])]
                if injected:
                    # No wake or implicit reopen. Restore only the fixture's original state.
                    assert await h.store.read_feature(lambda c: c.execute(
                        "SELECT max(sequence) FROM v2_thread_events WHERE thread_id=?", (target,)).fetchone()[0]) == injected
                    await h.write_fixture("DELETE FROM v2_thread_lifecycle_events WHERE sequence=?", (injected,))
                    await h.write_fixture("DELETE FROM v2_thread_events WHERE sequence=?", (injected,))
                elif race == "enrollment":
                    await h.write_fixture("UPDATE review_rules SET enabled=1")
                elif race == "grant":
                    await change("grant", enabled=True, composite=stream, evidence="restored")
                elif race == "cutoff":
                    await cutoff("on")
                result = await invoke(h, rid, "publish", current, **data)
                assert result["thread_id"] == target and result["publication_key"] == key
                assert (await invoke(h, rid, "publish", current, **data))["event_id"] == result["event_id"]
                info = await invoke(h, rid, actor=current)
                assert not info["pending"] and not info["scope"]["automated"] and not info["scope"]["granted"]
                assert await raw_events() == 1
                assert (await publication_counts(h))[:3] == (before[0], before[1] + 1, before[2] + 1)
            finally:
                await h.composite.stop()
    asyncio.run(go())


def test_publication_switch_and_receipt_recovery(tmp_path):
    import thread_tags
    from test_thread_registry import OPERATOR

    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, _ = await public_review(h)
                target = await home(h)
                before = await publication_counts(h)
                await observation(h, rid, items=[])
                await h.surface.reconcile_reviews()
                assert await publication_counts(h) == before
                assert not await h.store.read_feature(lambda c: c.execute(
                    "SELECT 1 FROM v2_outbound_notices WHERE kind='review_due'").fetchone())
                events = set()
                for index in range(2):
                    run = await observation(h, rid)
                    info = await invoke(h, rid)
                    assert not info["pending"]
                    item, = [r for r in info["findings"] if r["run"] == run]
                    data = ask(item, f"Approve correction {index}?")
                    if not index:
                        await h.ledger.request("setting.set", {"name": thread_tags.APPEND_V2, "value": "off"}, OPERATOR)
                        assert (await invoke(h, rid, "publish", **data))["error_code"] == "invalid_transition"
                        assert await publication_counts(h) == before
                        await h.ledger.request("setting.set", {"name": thread_tags.APPEND_V2, "value": "on"}, OPERATOR)
                    sent = await invoke(h, rid, "publish", **data)
                    assert sent["thread_id"] == target
                    events.add(sent["event_id"])
                    await h.write_fixture("UPDATE review_questions SET receipt=NULL,recorded=NULL WHERE finding=?",
                                          (item["finding"],))
                    await h.surface.initialize_reviews()
                    again = await invoke(h, rid, "publish", **data)
                    assert again["event_id"] == sent["event_id"] and again["thread_id"] == target
                    assert not (await invoke(h, rid))["pending"]
                assert len(events) == 2
                assert (await publication_counts(h))[:3] == (1, 2, 2)
            finally:
                await h.composite.stop()
    asyncio.run(go())


async def prior_output(h, rid, target, *, filed=True):
    """Model the original batch using an actual prior desk filing, never the retired sender."""
    from review_runs import instant, stamp
    from test_review_runs import set_next_due

    await set_next_due(h, rid, datetime.now(timezone.utc) + timedelta(days=1))
    run = await observation(h, rid)
    item, = (await invoke(h, rid))["findings"]
    row, = (await history(h, rid))["runs"]
    key = "earlier-" + run
    text = "Choose? [" + item["finding"] + "]"
    event, saved = None, None
    if filed:
        sent = await h.composite.publish(dict(type="assistant.publish", request_id=key,
            composite_stream_id=h.composite.config.stream_id, publish_kind="prose", message=text,
            note_type="result", ref="report:" + row["report"], tags=["thread:" + target],
            _auth_context=await h.context()), actor_stream_id=B)
        event = str(sent["event_id"])
        saved = await h.store.read_feature(lambda c: c.execute(
            "SELECT created_at FROM v2_assistant_composite_publications WHERE publication_key=?", (key,)).fetchone()[0])
        saved = stamp(instant(saved))
    await h.write_fixture("""UPDATE review_outputs SET receipt=NULL,recorded=NULL,
        target=?,publication=?,message=? WHERE run=?""", (target, key, text, run))
    await h.write_fixture("UPDATE review_runs SET state='running',finished=NULL WHERE run=?", (run,))
    return row, item, key, text, event, saved


@pytest.mark.parametrize("case", ["timely", "late", "remove", "retire", "manual"])
def test_output_ownership_and_receipt_clock(tmp_path, case):
    from review_runs import instant, stamp
    from sessions import VerbError
    from test_recurring_schedule import operator_message

    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, change = await public_review(h)
                target = await home(h)
                stream = h.composite.config.stream_id
                if case in ("retire", "manual"):
                    await h.surface.recurring_pause(operator_message("schedule.recurring.pause", recurring_id=rid))
                    await change("retire")
                    if case == "retire":
                        with pytest.raises(VerbError, match="enroll"):
                            await change("grant", enabled=True, evidence="stale", composite=stream)
                        assert not (await invoke(h, rid))["scope"]["questions_enabled"]
                        return
                    await change("enroll", position="first", checks=["changes"], evidence="baseline",
                                 audience="operator", composite=stream)
                    run = await observation(h, rid)
                    await h.write_fixture("UPDATE review_outputs SET receipt='manual:'||receipt WHERE run=?", (run,))
                    await change("grant", enabled=True, composite=stream, evidence="new questions only")
                    assert (await invoke(h, rid, "publish", run=run))["error_code"] == "invalid_request"
                    info = await invoke(h, rid)
                    assert not info["pending"] and not info["scope"]["automated"]
                    assert (await invoke(h, rid, "publish", **ask(info["findings"][0])))["error_code"] == "invalid_transition"
                    row, = (await history(h, rid))["runs"]
                    assert row["state"] == "completed" and row["receipt"] == "manual:" + row["report"]
                    assert (await publication_counts(h))[:3] == (1, 0, 0)
                    return
                row, _, key, _, event, saved = await prior_output(h, rid, target, filed=case != "remove")
                if case == "remove":
                    # A terminal run leaves the unreceipted output as the sole deletion fence.
                    await h.write_fixture("UPDATE review_runs SET state='failed' WHERE run=?", (row["run"],))
                    with pytest.raises(VerbError, match="reconcile"):
                        await h.surface.recurring_delete(operator_message("schedule.recurring.delete", recurring_id=rid))
                    assert (await h.row(rid))["state"] == "active"
                    pending, = (await invoke(h, rid))["pending"]
                    assert pending["publication"] == key and pending["run"] == row["run"]
                    return
                # The event lands one microsecond before the boundary, or exactly at it.
                deadline = instant(saved) + timedelta(microseconds=1 if case == "timely" else 0)
                start = deadline - timedelta(seconds=row["finish_s"])
                await h.write_fixture("UPDATE review_runs SET started=? WHERE run=?", (stamp(start), row["run"]))
                await h.surface.initialize_reviews()
                for _ in range(2):
                    await h.surface.reconcile_reviews(datetime.now(timezone.utc) + timedelta(hours=2))
                result, = (await history(h, rid))["runs"]
                assert result["state"] == ("completed" if case == "timely" else "failed")
                assert result["reason"] == (None if case == "timely" else "publication_timeout")
                assert result["receipt"] == event and result["finished"] == saved
                assert await h.store.read_feature(lambda c: c.execute(
                    "SELECT recorded FROM review_outputs WHERE publication=?", (key,)).fetchone()[0]) == saved
                assert not (await invoke(h, rid))["pending"]
                assert (await publication_counts(h))[:3] == (1, 1, 1)
                assert not h.spawn.calls
            finally:
                await h.composite.stop()
    asyncio.run(go())


def test_pending_publication_expires_without_rerunning_or_losing_coverage(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, change = await public_review(h)
                target = await home(h)
                row, item, key, text, event, _ = await prior_output(h, rid, target)
                # Without the original target the filing cannot yet be verified.
                await h.write_fixture("UPDATE review_outputs SET target=NULL WHERE run=?", (row["run"],))
                await h.surface.initialize_reviews()
                await h.surface.reconcile_reviews(datetime.now(timezone.utc) + timedelta(seconds=row["finish_s"] + 1))
                info = await history(h, rid)
                failed, = info["runs"]
                assert info["config"]["position"] == row["run"]
                assert failed["state"] == "failed" and failed["reason"] == "publication_timeout"
                assert failed["receipt"] is None
                pending, = (await invoke(h, rid))["pending"]
                assert pending["run"] == row["run"] and pending["publication"] == key
                await h.write_fixture("UPDATE review_outputs SET target=? WHERE run=?", (target, row["run"]))
                await change("grant", enabled=True, composite=h.composite.config.stream_id, evidence="original filing")
                await h.surface.reconcile_reviews()
                info = await history(h, rid)
                recovered, = info["runs"]
                assert info["config"]["position"] == recovered["covered_through"] == row["run"]
                assert recovered["receipt"] == event and recovered["finished"] == failed["finished"]
                assert recovered["state"] == "failed" and recovered["reason"] == "publication_timeout"
                assert not (await invoke(h, rid))["pending"]
                assert (await publication_counts(h))[:3] == (1, 1, 1)
                assert not h.spawn.calls
            finally:
                await h.composite.stop()
    asyncio.run(go())


def test_cli_to_daemon_review_decision(tmp_path):
    cli_review(tmp_path, question=False)


def test_cli_to_daemon_review_question(tmp_path):
    cli_review(tmp_path, question=True)


def cli_review(tmp_path, question):
    from main import assemble_server
    import os
    from pathlib import Path
    import sys
    async def go():
        async with fd_harness(tmp_path) as h:
            if question:
                rid, _ = await public_review(h)
                target = await home(h)
            else:
                rid = await enrolled(h)
            await observation(h, rid)
            server = assemble_server(host="127.0.0.1", port=0, store=h.store,
                                     sessions=h.sessions, local_host="fixture-node")
            server.window_schedule = h.surface
            server.handlers.update(h.surface.wire_handlers())
            port = await server.bind()
            services = Path(__file__).resolve().parents[2]
            env = dict(HOME=str(tmp_path), PATH=os.environ["PATH"], LANG="C.UTF-8",
                       AGENT_ORCH_WS_URL=f"ws://127.0.0.1:{port}", AGENT_ORCH_TOKEN="",
                       AGENT_ORCH_STREAM_ID=B, AGENT_ORCH_STREAM_TOKEN=h.tokens[B],
                       AGENT_ORCH_HOST_ID="fixture-node",
                       PYTHONPATH=os.pathsep.join([str(services / "agent-orch"), str(services)]))
            async def command(*args):
                proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_orch.cli",
                    "schedule", "recurring", "review", rid, *args, env=env,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                try:
                    out, err = await asyncio.wait_for(proc.communicate(), 15)
                    assert proc.returncode == 0, (out, err)
                    return json.loads(out)
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.communicate()
            try:
                first, = (await command("findings"))["findings"]
                if question:
                    args = ("publish", "--data", json.dumps(ask(first)), "--request-id", str(uuid.uuid4()))
                    sent = await command(*args)
                    assert sent["thread_id"] == target
                    assert (await command(*args))["event_id"] == sent["event_id"]
                    assert (await publication_counts(h))[:2] == (1, 1)
                args = ("dismiss", "--data", json.dumps(dict(finding=first["finding"], revision=1,
                        reason="duplicate", evidence="original correction")), "--request-id", str(uuid.uuid4()))
                assert (await command(*args))["state"] == "dismissed"
                assert (await command(*args))["revision"] == 2
                assert not (await command("history"))["issues"]
            finally:
                await server.close()
                if question:
                    await h.composite.stop()
    asyncio.run(go())


def test_result_due_uses_report_time_and_concurrent_decisions(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            await observation(h, rid, accepted=_iso(datetime.now(timezone.utc)-timedelta(days=3)))
            finding, = (await invoke(h, rid, overdue=True))["findings"]
            assert finding["due"] < _iso(datetime.now(timezone.utc)-timedelta(days=1))
            async def decide(reason):
                return await invoke(h, rid, "dismiss", finding=finding["finding"], revision=1,
                                    reason=reason, evidence="prior check")
            replies = await asyncio.gather(decide("duplicate"), decide("incorrect"))
            assert {r.get("error_code") for r in replies} == {None, "generation_conflict"}
            assert len((await invoke(h, rid, finding=finding["finding"]))["decisions"]) == 1
    asyncio.run(go())


@pytest.mark.parametrize("equivalent", [True, False])
def test_verified_stream_token_cannot_issue_operator_grant(tmp_path, equivalent):
    async def go():
        async with fd_harness(tmp_path) as h:
            try:
                rid, _ = await public_review(h)
                h.server._seat_operator_authority = equivalent
                result = await invoke(h, rid, "grant", enabled=False, evidence="seat request",
                                      composite=h.composite.config.stream_id)
                assert result["error_code"] == "not_authorized"
                assert (await invoke(h, rid, actor=C))["error_code"] == "not_authorized"
                run = await observation(h, rid)
                reply = await invoke(h, rid, "publish", run=run)
                assert reply["error_code"] == "invalid_request"
                assert (await publication_counts(h))[1] == 0
            finally:
                await h.composite.stop()
    asyncio.run(go())


@pytest.mark.parametrize("ref", ["decision", "shipment", "source", "old-proof"])
def test_verification_canonicalizes_historical_references(tmp_path, ref):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            await observation(h, rid, items=[dict(key="a", summary="review", evidence=" source\t")])
            item, = (await invoke(h, rid))["findings"]
            key = item["finding"]
            await invoke(h, rid, "accept", finding=key, revision=1, owner="desk",
                         objective="count", evidence=" decision ", due=_iso(datetime.now(timezone.utc)+timedelta(days=1)))
            await invoke(h, rid, "link", finding=key, revision=2, work="spec_project__example",
                         evidence="link", proof=" shipment ")
            # Older entries can contain whitespace even after new writes are normalized.
            await h.write_fixture("UPDATE review_decisions SET detail=json_set(detail,'$.approval',?) WHERE revision=2",
                                  ("\told-proof\n",))
            args = dict(finding=key, revision=3, passed=True)
            assert (await invoke(h,rid,"verify",**args,evidence=ref))["error_code"] == "invalid_transition"
            assert (await invoke(h,rid,"verify",**args,evidence="independent observation"))["state"] == "resolved"
    asyncio.run(go())


def test_dismissal_needs_a_fresh_approval_on_each_reopen(tmp_path):
    async def go():
        async with fd_harness(tmp_path) as h:
            rid = await enrolled(h)
            await observation(h, rid)
            item, = (await invoke(h, rid))["findings"]
            key = item["finding"]
            for rev in (1, 3):
                dismissed = await invoke(h, rid, "dismiss", finding=key, revision=rev,
                                         evidence="desk decision", reason="already addressed")
                assert dismissed["state"] == "dismissed"
                data = dict(finding=key, revision=rev+1, evidence="new reason", approval="consent-A")
                if rev == 3:
                    # A historical padded reference is the same approval.
                    await h.write_fixture("""UPDATE review_decisions SET detail=json_set(detail,'$.approval',?)
                        WHERE finding=? AND revision=3""", (" consent-A ", key))
                    denied = await invoke(h, rid, "reopen", **dict(data, approval="consent-A "))
                    assert denied.get("error_code") == "invalid_transition"
                    data["approval"] = "consent-B"
                request = str(uuid.uuid4())
                opened = await invoke(h, rid, "reopen", request=request, **data)
                assert opened["state"] == "open"
                assert await invoke(h, rid, "reopen", request=request, **data) == opened
    asyncio.run(go())
