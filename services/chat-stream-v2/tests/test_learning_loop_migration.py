"""Replay two consecutive pilot batches, an interrupted cutover and a post-cutover rollback."""
import pytest

import guidance_cursor as legacy
import guidance_selector as sel
import learning_migration as migration
from test_retro_guidance_rpc import auth
import thread_tags
from test_learning_loops import journey


def pilot(c, repo):
    thread_tags.initialize(c)
    thread_tags.set_setting(c, "check.guidance.mode", "on")
    c.execute("INSERT INTO v2_guidance_cursor VALUES('guidance',?,?,?)", (repo.change, repo.base, legacy.stamp(100)))
    expected = set()
    for n, sizes in enumerate(((6, 7), (10, 7, 6, 7, 4, 4, 1, 6), (1, 1)), 1):
        bid = f"batch-{n}"
        parts = []
        for index, size in enumerate(sizes, 1):
            part = []
            for i in range(size):
                rid = f"r-{n}-{index}-{i}"
                rev = dict(rev_id=rid, sha=repo.change, before="old", after="new")
                part.append(dict(case_id="case-" + rid, path="AGENTS.md", section="Rule", revisions=[rev], adjacent=[]))
                expected.add("changes:" + rid)
            parts.append(part)
        packet = dict(batch_id=bid, parts=parts, ranges=[{"from": repo.base, "to": repo.change}], stats={})
        text = sel.canonical(packet)
        c.execute("""INSERT INTO v2_guidance_batch
            (batch_id,seq,name,from_sha,to_sha,parts,packet_sha,packet,state,covered_parts,created_at)
            VALUES(?,?,'guidance',?,?,?,?,?,?,?,?)""",
                  (bid, n, repo.base, repo.change, len(parts), sel.digest(text), text,
                   "reviewed" if n == 3 else "prepared", "[1]" if n == 3 else "[]", legacy.stamp(100)))
    c.execute("""INSERT INTO v2_guidance_gap(gap_id,name,kind,ref,reason,created_at)
                 VALUES('missing','guidance','missing_range','old','missing history','old')""")
    for n in (1, 2):
        c.execute("""INSERT INTO v2_guidance_gap(gap_id,name,kind,ref,reason,created_at)
                     VALUES(?,'guidance','truncated',?,'2000 commits','old')""", (f"truncated-{n}", f"batch-{n}"))
    return expected


def test_pilot_rehearsal(tmp_path, monkeypatch):
    async def check(d):
        ids = await d.db(lambda c: pilot(c, d.repo))
        await d.change("add", "memory", config=d.memory)
        with pytest.raises(ValueError, match="cutover_required"):
            await d.change("enable", "memory")
        params = dict(reconciliation=dict(first_week="preserve assessment", hold="pending review",
                      receipts="desk reviewed receipts", desk_generation=d.h.generation))
        initial = await d.stage("cutover", "memory", **params)
        approval = await d.consent(initial)
        await d.db(lambda c: c.execute("UPDATE v2_guidance_batch SET attempt=2 WHERE seq=1").rowcount)
        with pytest.raises(ValueError, match="snapshot_changed"):
            await d.rpc("apply", **approval)
        assert not await d.db(migration.producer)
        await d.change("cutover", "memory", **params)
        assert await d.db(migration.producer) == "memory"
        for fn in (lambda c: thread_tags.set_setting(c, "check.guidance.mode", "off"),
                   lambda c: thread_tags.remove_check(c, "guidance")):
            with pytest.raises(ValueError, match="use_learning"):
                await d.db(fn)
        with pytest.raises(ValueError, match="use_learning"):
            await d.h.retro.request(d.h.composite, "guidance", "review",
                                    dict(batch_id="batch-1", status="failed"), auth(d.h))
        status = await d.rpc("status", id="memory")
        assert status["hold"] and len(status["issues"]) == 3
        assert status["migration"]["phase"] == "cutover"
        assert status["coverage"] == dict(collected=60, reviewed=1, backlog=59)
        assert {x[0] for x in await d.db(lambda c: c.execute("SELECT evidence FROM learning_evidence").fetchall())} == ids
        await d.tick(1900000000)
        assert (await d.rpc("status", id="memory"))["coverage"]["collected"] == 60
        await d.change("release", "memory")
        d.repo.commit({"docs/projects/one.md": "## Goal\nUseful", "agents/added.md": "## Added\nNew rule"})
        await d.tick(1900000000)
        status = await d.rpc("status", id="memory")
        assert {g["name"] for g in status["groups"] if g["collected"]} == {"changes", "inventory"}
        assert len({g["last_range"] for g in status["groups"]}) == 1
        assert status["coverage"]["collected"] > 60
        pending = next(r for r in status["outstanding"] if r["at"] != 1900000000)
        res = await d.reserve(pending["run"], await d.seat())
        with pytest.raises(ValueError, match="reconcile_attempts"):
            await d.stage("rollback", "memory", **params)
        with pytest.raises(ValueError, match="reconcile"):
            await d.reserve(pending["run"], await d.seat("second"))
        from test_learning_loop_reviews import proposal
        eid = next(iter(res["packet"]["items"]))
        item = proposal(1, eid)
        item["fields"].update(symptom="Duplicate guidance", change="Merge the redundant rule into the existing section")
        outcome = await d.finish(res, proposals=[item])
        assert len(outcome["findings"]) == 1
        original = await d.rpc("status", id="memory")
        assert original["outcomes"][0]["state"] == "pending" and original["revision"] == 1
        with pytest.raises(ValueError, match="not_approved"):
            await d.rpc("claim", finding=outcome["findings"][0], version=1, owner="team")
        await d.change("rollback", "memory", **params)
        assert not await d.db(migration.producer)
        with pytest.raises(ValueError, match="refresh_epoch"):
            await d.h.retro.request(d.h.composite, "guidance", "review",
                                    dict(batch_id="batch-2", status="failed"), auth(d.h))
        assert (await d.db(legacy.cursor))["read_sha"] == d.repo.change
        result = await d.db(lambda c: thread_tags.check_settings(c, "guidance"))
        assert result["mode"] == "on"
        assert ids <= {x[0] for x in await d.db(lambda c: c.execute("SELECT evidence FROM learning_evidence").fetchall())}
        assert (await d.rpc("status", id="memory"))["state"] == "paused"
    journey(tmp_path, monkeypatch, check)
