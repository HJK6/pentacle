"""Evidence selection, interrupted attempts and private, version-specific decisions."""
import json
import time

import pytest

from learning_readers import memory
from test_learning_loops import journey
from test_retro_guidance_rpc import ASSISTANT


def proposal(n, eid):
    return dict(fields=dict(symptom=f"Repeated lookup {n}", change=f"Link rule {n} in the index",
                            benefit="Fewer searches", downside="Index maintenance", baseline="Three lookups",
                            test="Compare retrieval steps", trigger="Next comparable lookup", priority=n),
                evidence=[eid])


def test_scoped_inputs_and_approval(tmp_path, monkeypatch):
    async def check(d):
        await d.h.composite.accept_input(dict(message="ordinary "*180 + "Actually please keep the schedule.\npassword=remove-me",
                                             msg_id="mixed", request_id="mixed"), operator_principal="operator:fixture")
        await d.h.route("expired")
        await d.db(lambda c: c.execute("""DELETE FROM session_event_tail WHERE stream_id=? AND identity='assistant-input:expired'""",
                                      (ASSISTANT,)).rowcount)
        await d.change("add", "assistant", config=d.activity)
        await d.change("enable", "assistant")
        await d.h.route("captured")
        await d.db(lambda c: c.execute("""DELETE FROM session_event_tail WHERE stream_id=? AND identity='assistant-input:captured'""",
                                      (ASSISTANT,)).rowcount)
        stat = await d.rpc("status", id="assistant")
        due = stat["groups"][0]["due"]
        await d.tick(due)
        stat = await d.rpc("status", id="assistant")
        assert stat["issues"] and stat["coverage"]["backlog"] > 0
        rid = stat["recent"][0]["run"]
        packet = await d.rpc("packet", run=rid)
        assert any(x["input_identity"] == "captured" for x in packet["items"].values())
        assert not any(x["input_identity"] == "expired" for x in packet["items"].values())
        assert "remove-me" not in json.dumps(packet)
        mixed = next(x for x in packet["items"].values() if x["input_identity"] == "mixed")
        assert "correction" in mixed["reasons"] and "Actually" in mixed["request"]
        assert packet["groups"]["weekly"]["ordinary"] > 0
        seat = await d.seat()
        assert (await d.reserve(rid, seat, grant=None))["state"] == "held"
        attempt = await d.reserve(rid, seat)
        result = await d.finish(attempt, sources=["forbidden:secret"])
        assert result["rejected"] == "citation"
        assert (await d.rpc("status", id="assistant"))["hold"]
        await d.change("release", "assistant")
        attempt = await d.reserve(rid, await d.seat("reviewer"), kind="retry")
        choices = [proposal(n, next(iter(attempt["packet"]["items"]))) for n in range(1, 5)]
        done = await d.finish(attempt, proposals=choices)
        assert done["state"] == "reviewed"
        ids = done["findings"]
        preview = await d.rpc("preview", findings=ids)
        message = await d.publish(preview["message"])
        await d.rpc("show", findings=ids, message=message)
        decision = await d.reply(message, "approve 1\napprove 2\nreject 3\ndiscuss 4")
        result = await d.rpc("decide", input=decision, message=message)
        assert list(result.values()) == ["approved", "approved", "rejected", "discussion"]
        sibling = await d.reply(message, "discuss 4")
        await d.rpc("decide", input=sibling, message=message)
        for i in (2, 3):
            with pytest.raises(ValueError, match="not_approved"):
                await d.rpc("claim", finding=ids[i], version=1, owner="team")
        await d.reply(message, "Wait a moment")
        with pytest.raises(ValueError, match="choice"):
            await d.rpc("claim", finding=ids[0], version=1, owner="team")
        renew = await d.reply(message, "approve 1\napprove 2")
        sibling = await d.reply(message, "discuss 4")
        await d.rpc("decide", input=renew, message=message)
        await d.rpc("decide", input=sibling, message=message)
        for i in (0, 1):
            claim = await d.rpc("claim", finding=ids[i], version=1, owner="team")
            with pytest.raises(ValueError, match="not_approved"):
                await d.rpc("claim", finding=ids[i], version=1, owner="team")
            await d.rpc("settle", finding=ids[i], version=1, receipt=claim["receipt"], deployment="release-proof",
                        due=int(time.time()))
        with pytest.raises(ValueError, match="comparison_required"):
            await d.rpc("verify", finding=ids[0], version=1, attempt=attempt["attempt"], outcome="improved",
                        observation="Shipped")
        await d.tick(due + 8 * 86400)
        follow = (await d.rpc("status", id="assistant"))["recent"][0]["run"]
        comparison = await d.reserve(follow, await d.seat("comparison"), kind="verification")
        assert len(comparison["packet"]["verify"]) == 2
        await d.finish(comparison)
        for i in (0, 1):
            await d.rpc("verify", finding=ids[i], version=1, attempt=comparison["attempt"],
                        outcome=("improved", "insufficient")[i],
                        observation=("One lookup on next request", "No new matching task")[i])
        assert len((await d.rpc("status", id="assistant"))["overdue_verification"]) == 1
        async def verified():
            items = (await d.rpc("status", id="assistant"))["outcomes"]
            return next(x for x in items if x["finding"] == ids[0])
        saved = await verified()
        assert saved["owner"] == "team" and saved["receipt"] and saved["outcome"] == "improved"
        repeat = await d.reply(message, "approve 1")
        with pytest.raises(ValueError, match="already_claimed"):
            await d.rpc("decide", input=repeat, message=message)
        with pytest.raises(ValueError, match="not_approved"):
            await d.rpc("claim", finding=ids[0], version=1, owner="again")
        assert await verified() == saved
        revised = await d.rpc("revise", finding=ids[3], version=1,
                              fields=dict(choices[3]["fields"], change="Try a narrower review input"))
        assert revised["version"] == 2
        with pytest.raises(ValueError):
            await d.rpc("decide", input=decision, message=message)
        shown = await d.rpc("preview", findings=[ids[3]])
        second = await d.publish(shown["message"])
        await d.rpc("show", findings=[ids[3]], message=second)
        prior = await d.reply(second, "approve 1")
        await d.rpc("decide", input=prior, message=second)
        withdraw = await d.reply(second, "withdraw 1")
        with pytest.raises(ValueError, match="superseded"):
            await d.rpc("claim", finding=ids[3], version=2, owner="team")
        await d.rpc("decide", input=withdraw, message=second)
        with pytest.raises(ValueError, match="stale"):
            await d.rpc("decide", input=prior, message=second)
        await d.tick(due + 16 * 86400)
        following = (await d.rpc("status", id="assistant"))["recent"][0]
        packet = await d.rpc("packet", run=following["run"])
        assert [v["finding"] for v in packet["verify"]] == [ids[1]]
        late = await d.reply(message, "withdraw 2")
        assert (await d.rpc("decide", input=late, message=message))[ids[1]] == "conflict"
    journey(tmp_path, monkeypatch, check)


def test_memory_rotation_exclusions_deletion_and_remainder(tmp_path, monkeypatch):
    async def check(d):
        d.repo.commit({"docs/projects/old.md": "## Rule\nUse one route.",
                       "docs/projects/duplicate.md": "## Rule\nUse one route.",
                       "docs/projects/ref.md": "## Guide\n[Old](old.md)",
                       "docs/personal/p.md": "unrelated", "docs/abilities/private.md": "unrelated",
                       "work/active/demo/spec.md": "## Goal\nUseful.\n## Tracking\nlog churn",
                       "docs/projects/catalog.md": "generated"})
        g = dict(d.memory["groups"]["inventory"], limit=1)
        items, pos, _, _ = memory(d.host, g, {})
        d.repo.commit({"docs/projects/old.md": None, "skills/new/SKILL.md": "## Next\nAdded."})
        while pos.get("head"):
            page, pos, _, _ = memory(d.host, g, pos)
            items.extend(page)
        assert len({i["path"] for i in items}) == len(items)
        assert len([i for i in items if "Use one route" in i["after"]]) == 2
        assert all(x not in json.dumps(items) for x in ("unrelated", "log churn", "generated", "Added."))
        changes, end, _, gaps = memory(d.host, d.memory["groups"]["changes"], {})
        assert any(x["deleted"] and x["path"].endswith("old.md") for x in changes)
        assert any(not link["available"] for x in changes for link in x["links"])
        d.repo.commit({"docs/projects/ref.md": "## Related\n[Related](duplicate.md)"})
        following, end, _, _ = memory(d.host, d.memory["groups"]["changes"], end)
        support = next(value for item in following for value in item["supporting"].values())
        assert support["path"] == "docs/projects/duplicate.md" and "Use one route" in support["excerpt"]
        assert not gaps and not memory(d.host, d.memory["groups"]["changes"], end)[0]
    journey(tmp_path, monkeypatch, check)


def test_task_projections_keep_exception_context_without_private_fields(tmp_path, monkeypatch):
    from guidance_cursor import stamp
    from learning_readers import activity
    async def check(d):
        route = await d.h.route("linked")
        now = time.time()
        def insert(c):
            for n in range(2):
                c.execute("""INSERT INTO v2_assistant_composite_operations
                    (operation_id,stream_id,dispatch_id,operation,payload_digest,payload_json,created_at)
                    VALUES(?,?,?,'lane.decision','digest',?,?)""",
                    (f"step-{n}", ASSISTANT, route["dispatch_id"],
                     json.dumps(dict(rationale="Simplify review", hidden="not-in-packet")), stamp(now)))
            c.execute("""INSERT INTO v2_assistant_owed(owed_id,stream_id,label,source_kind,source_id,source_ids,
                    due_at,state,actor_stream_id,actor_generation,created_at,source_at,closed_at)
                    VALUES('owed',?,'not-in-packet','message','linked','[]',?,'closed','team','g',?,?,?)""",
                      (ASSISTANT, stamp(now - 2), stamp(now), stamp(now), stamp(now)))
            c.execute("""INSERT INTO v2_assistant_composite_terminal_reports
                      VALUES('outcome',?,'lane',?,'team','g','hash',?)""", (ASSISTANT, route["dispatch_id"], stamp(now)))
            c.execute("""INSERT INTO v2_reports(report_id,from_stream_id,session_generation,status,summary,reason,
                         ingested_at,created_at) VALUES('outcome','team','g','success','not-in-packet',
                         'completed after retry',?,?)""", (stamp(now), now))
            c.execute("""INSERT INTO v2_assistant_handoff_receipts
                      VALUES('local','handoff','team','g','not-in-packet','hash','new',?)""", (now,))
            c.execute("""INSERT INTO v2_usage_records VALUES('local','codex','session','cumulative','team','g',?)""",
                      (json.dumps(dict(input_total=300, cached_input=200, output=80, reasoning=5)),))
            c.execute("INSERT INTO v2_retro_report(report_id,report_message_id,conversation_id,created_at) VALUES('rr','msg',?,?)",
                      (ASSISTANT, stamp(now)))
            c.execute("INSERT INTO v2_retro_proposal(proposal_id,report_id,ordinal) VALUES('p','rr',1)")
            c.execute("INSERT INTO v2_retro_version VALUES('p',1,'a','b','c','d','e','[]','hash',?)", (stamp(now),))
            c.execute("""INSERT INTO v2_retro_feedback(proposal_id,version,kind,note,source_message_id,created_at)
                         VALUES('p',1,'wrong','not-in-packet','linked',?)""", (stamp(now),))
            c.execute("""INSERT INTO v2_retro_decision(proposal_id,version,verb,source_message_id,created_at,input_at)
                         VALUES('p',1,'reject','linked',?,?)""", (stamp(now), stamp(now)))
        await d.db(insert)
        cfg = d.activity["groups"]["weekly"]
        observed, pos, stats, gaps = await d.db(lambda c: activity(c, d.host, cfg, {}, now + 1))
        item = next(x for x in observed if x["input_identity"] == "linked")
        assert {"feedback", "repeated", "late"} <= set(item["reasons"])
        assert "not-in-packet" not in json.dumps(observed)
        assert item["transfers"][0]["idempotency_key"] == "handoff"
        assert item["reports"][0]["status"] == "success"
        assert item["prior"][0]["verb"] == "reject" and item["prior"][0]["feedback_id"]
        assert item["checkpoints"][0]["provider"] == "codex"
        assert item["operations"][0]["rationale"] == "Simplify review"
        assert stats["exceptions"] >= 1 and not gaps
        repeated = await d.db(lambda c: activity(c, d.host, cfg, pos, now + 2))
        assert next(x for x in repeated[0] if x["input_identity"] == "linked")["revision"] == item["revision"]
    journey(tmp_path, monkeypatch, check)


def test_one_sample_across_restarted_window(tmp_path, monkeypatch):
    from guidance_cursor import stamp
    from guidance_selector import digest
    from learning_readers import activity

    async def check(d):
        cfg = dict(d.activity["groups"]["weekly"], start=100, sample=2)
        ordinary = sorted((f"item-{i}" for i in range(401)), key=lambda k: (digest(k), k))
        # Put the two winners after the first page. Include one success with a real status label.
        order = ordinary[2:] + ["exception", ordinary[1], ordinary[0]]
        def seed(c):
            for i, name in enumerate(order):
                body = "Actually fix it" if name == "exception" else 'Explain "wrong" in this document'
                c.execute("""INSERT INTO v2_assistant_composite_routes
                    (route_id,stream_id,input_identity,payload_digest,input_request_id,event_id,body,
                     actor_stream_id,routing_state,delivery_state,dispatch_id,created_at,updated_at)
                    VALUES(?,?,?,'hash',?,?,?,?,'resolved','landed',?,?,?)""",
                          (name, ASSISTANT, name, name, -i-1, body, d.host["operator"], name, stamp(100+i), stamp(100+i)))
                c.execute("INSERT INTO learning_input_proof VALUES(?,?,?,'hash',?)", (name, ASSISTANT, -i-1, name))
            c.execute("""INSERT INTO v2_assistant_composite_terminal_reports
                      VALUES('done',?,'lane',?,'team','g','hash',?)""", (ASSISTANT, ordinary[0], stamp(520)))
            c.execute("""INSERT INTO v2_reports(report_id,from_stream_id,session_generation,status,summary,
                         ingested_at,created_at) VALUES('done','team','g','done','ok',?,?)""", (stamp(520), 520))
        await d.db(seed)
        pos = {}
        observed = []
        for page in range(3):
            items, pos, stats, gaps = await d.db(lambda c: activity(c, d.host, cfg, pos, 600 + page))
            assert not gaps and stats["high"] == stamp(600)
            pos = json.loads(json.dumps(pos))
            observed.extend(items)
            if page < 2:
                assert stats["remaining"] and all(i["reasons"] for i in items)
        assert not stats["remaining"] and stats["ordinary"] == 401 and stats["selected"] == 2
        assert [i["route_id"] for i in observed] == ["exception", *ordinary[:2]]
        assert not observed[1]["reasons"]
    journey(tmp_path, monkeypatch, check)
