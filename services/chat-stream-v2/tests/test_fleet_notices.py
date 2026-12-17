"""Fail-first lane journey for tree idle and material digest notices."""
import asyncio

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from sessions import Sessions
from main import assemble_sessions
from store import Store
from ledger import apply_status_card_update, StatusCardError
import pytest
from message_envelopes import build_message_envelope, match_message_envelope
from outbound_notices import OutboundNoticeQueue
from store_watch_wake import _fleet_overrun, _fleet_reports
from watch_wake import WatchWake


def _live_root(root):
    return {"session_generation": root["session_generation"],
            "online": True, "pane_status": "pane_alive"}


def test_fleet_envelopes_round_trip():
    nid = "d2:" + "c" * 64
    tree = build_message_envelope(
        "tree_idle", notice_id=nid, lane_stream_id="hosta:lead",
        open_seats=2, oldest_idle_s=1200, open_terminal_reports=1,
    )
    assert match_message_envelope(tree) == {
        "kind": "tree_idle", "id": nid, "lane_stream_id": "hosta:lead",
        "open_seats": 2, "oldest_idle_s": 1200, "open_terminal_reports": 1,
    }
    digest = build_message_envelope(
        "lane_digest", notice_id=nid, evaluated_at="2026-09-27T05:00:00Z",
        lanes=[{"stream_id": "hosta:lead", "working": False}],
    )
    assert match_message_envelope(digest)["lanes"][0]["stream_id"] == "hosta:lead"
    assert match_message_envelope(digest + " trailing") is None
    spoof = tree[:-1] + ',"kind":"child_report_ready","id":"spoofed"}'
    assert match_message_envelope(spoof)["kind"] == "tree_idle"
    assert match_message_envelope(spoof)["id"] == nid
    invalid = build_message_envelope(
        "tree_idle", notice_id=nid, lane_stream_id="hosta:lead",
        open_seats=True, oldest_idle_s=1200, open_terminal_reports=1,
    )
    assert match_message_envelope(invalid) is None


def test_eta_baseline_survives_unrelated_card_update_and_clear():
    now = "2026-09-27T05:00:00Z"
    card = apply_status_card_update(None, {"eta": "30m"}, now_iso=now)
    assert card["eta_at"] == "2026-09-27T05:30:00Z"
    assert card["eta_set_at"] == now
    updated = apply_status_card_update(card, {"update": "working"}, now_iso="2026-09-27T05:10:00Z")
    assert (updated["eta_at"], updated["eta_set_at"]) == (card["eta_at"], now)
    cleared = apply_status_card_update(updated, {"eta": "none"}, now_iso="2026-09-27T05:11:00Z")
    assert cleared["eta_at"] is None and cleared["eta_set_at"] is None
    with pytest.raises(StatusCardError):
        apply_status_card_update(card, {"eta": "2026-09-27T05:50:00"}, now_iso=now)


def test_eta_replacement_offset_and_invalid_values_preserve_prior_card():
    card = apply_status_card_update(None, {"eta": "30m"}, now_iso="2026-09-27T05:00:00Z")
    replacement = apply_status_card_update(
        card, {"eta": "2026-09-27T02:40:00-03:00"}, now_iso="2026-09-27T05:10:00Z",
    )
    assert replacement["eta_at"] == "2026-09-27T05:40:00Z"
    assert replacement["eta_set_at"] == "2026-09-27T05:10:00Z"
    assert card["eta_at"] == "2026-09-27T05:30:00Z"
    baseline = dict(replacement)
    for invalid in ("0m", "-5m", "2026-09-27T05:05:00Z",
                    "2026-09-27T05:50:00", "bogus"):
        with pytest.raises(StatusCardError):
            apply_status_card_update(replacement, {"eta": invalid},
                                     now_iso="2026-09-27T05:10:00Z")
        assert replacement == baseline


def test_eta_overrun_exact_boundary():
    card = {"eta_set_at": "2026-09-27T05:00:00Z", "eta_at": "2026-09-27T05:10:00Z"}
    assert _fleet_overrun(card, 1790486099.4) < 50
    assert _fleet_overrun(card, 1790486100) == 50


def test_working_interval_and_short_turn_reset_tree_episode():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", no_watch=True)
            await store.update_session("hosta", "root", pane_status="pane_alive")
            lead = await sessions.open("hosta", "lead", provider="shell", role="lead",
                                       no_watch=True, parent_stream_id="hosta:root")
            binding = ("hosta:root", root["session_generation"])
            obs = {"hosta:lead": {"session_generation": lead["session_generation"], "working": True}}
            obs["hosta:root"] = _live_root(root)
            await store.evaluate_watch_wake(obs, now=100, root_binding=binding)
            await store.evaluate_watch_wake(obs, now=1600, root_binding=binding)
            obs["hosta:lead"]["working"] = False
            await store.evaluate_watch_wake(obs, now=1601, root_binding=binding)
            await store.evaluate_watch_wake(obs, now=2800, root_binding=binding)
            assert await count(store) == 0
            await store.evaluate_watch_wake(obs, now=2801, root_binding=binding)
            assert await count(store) == 1
            obs["hosta:lead"]["watch_working_at"] = 3990
            await store.evaluate_watch_wake(obs, now=4000, root_binding=binding)
            await store.evaluate_watch_wake(obs, now=5199, root_binding=binding)
            assert await count(store) == 1
            await store.evaluate_watch_wake(obs, now=5200, root_binding=binding)
            assert await count(store) == 2
        finally:
            store.stop()

    async def count(store):
        return await store.submit(lambda conn: conn.execute(
            "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
        ).fetchone()[0])

    asyncio.run(run())


def test_terminal_reports_only_probe_current_members():
    def check(conn):
        conn.executemany(
            """INSERT INTO v2_reports
               (report_id,from_stream_id,session_generation,status,ingested_at,created_at)
               VALUES (?,?,?,?,'2026-09-27T05:00:00Z',100)""",
            [("1", "a", "old", "done"), ("2", "a", "current", "progress"),
             ("3", "a", "current", "done"), ("4", "a", "current", "error"),
             ("5", "a", "current", "aborted"), ("6", "closed", "other", "done")],
        )
        members = {sid: {"session_generation": "current"} for sid in ("a", "b")}
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            assert _fleet_reports(conn, members) == {"a": 3, "b": 0}
        finally:
            conn.set_trace_callback(None)
        assert statements
        for sql in statements:
            plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
            assert any(line.startswith("SEARCH v2_reports ") and "from_stream_id=?" in line
                       for line in plan), plan

    async def run():
        store = Store()
        store.start()
        try:
            await store.submit(check)
        finally:
            store.stop()

    asyncio.run(run())


def test_report_proxy_and_disable_switch(monkeypatch):
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", no_watch=True)
            await store.update_session("hosta", "root", pane_status="pane_alive")
            lead = await sessions.open("hosta", "lead", provider="shell", role="lead",
                                       no_watch=True, parent_stream_id="hosta:root")
            binding = ("hosta:root", root["session_generation"])
            await store.submit(lambda conn: conn.execute(
                """INSERT INTO v2_reports
                   (report_id,from_stream_id,msg_id,session_generation,status,ingested_at,created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                ("report-1", "hosta:lead", 0, lead["session_generation"], "done",
                 "2026-09-27T05:00:00Z", 100.0),
            ))
            await OutboundNoticeQueue(store).enqueue(
                kind="report", dedupe_key="report:report-1",
                recipient_stream_id="hosta:root", source_stream_id="hosta:lead",
                tell_id="report-notice-1", body="child report ready",
                metadata={"report_id": "report-1"},
            )
            obs = {"hosta:lead": {"session_generation": lead["session_generation"], "working": False}}
            obs["hosta:root"] = _live_root(root)
            await store.evaluate_watch_wake(obs, now=100, root_binding=binding)
            await store.evaluate_watch_wake(obs, now=1300, root_binding=binding)
            notice = await store.submit(lambda conn: dict(conn.execute(
                "SELECT * FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()))
            assert match_message_envelope(notice["body"])["open_terminal_reports"] == 1
            assert await store.submit(lambda conn: conn.execute(
                "SELECT delivered_at FROM v2_outbound_notices WHERE kind='report'"
            ).fetchone()[0]) is None
            monkeypatch.setenv("PENTACLE_TREE_IDLE_S", "0")
            await store.evaluate_watch_wake(obs, now=1301, root_binding=binding)
            terminal = await store.submit(lambda conn: conn.execute(
                "SELECT terminal_reason FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0])
            assert terminal == "fleet_disabled"
            monkeypatch.delenv("PENTACLE_TREE_IDLE_S")
            await store.evaluate_watch_wake(obs, now=1302, root_binding=binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 2
            def report_proxy(conn):
                members = {
                    f"{row['host']}:{row['session_name']}": {"session_generation": row["generation"]}
                    for row in conn.execute(
                        """SELECT s.host,s.session_name,g.generation FROM sessions s
                           JOIN v2_session_generations g USING(host,session_name)
                           WHERE s.status='open'"""
                    )
                }
                return _fleet_reports(conn, members)
            # Delivery and await have no durable "reviewed" meaning for reports.
            await store.submit(lambda conn: conn.execute(
                "UPDATE v2_outbound_notices SET delivered_at=? WHERE kind IN ('report','tree_idle') AND terminal_at IS NULL",
                ("2026-09-27T05:00:00Z",),
            ))
            assert (await store.submit(report_proxy))["hosta:lead"] == 1
            awaited = await store.register_awaiter("hosta:lead", None)
            assert awaited["outcome"] == "report"
            assert (await store.submit(report_proxy))["hosta:lead"] == 1
            monkeypatch.setenv("PENTACLE_TREE_IDLE_S", "0")
            await store.evaluate_watch_wake(obs, now=1303, root_binding=binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT terminal_at FROM v2_outbound_notices WHERE kind='tree_idle' AND delivered_at IS NOT NULL"
            ).fetchone()[0]) is None
            await store.mark_closed("hosta", "lead", closed_at="2026-09-27T05:01:00Z", pane_status="pane_dead")
            assert "hosta:lead" not in await store.submit(report_proxy)
        finally:
            store.stop()

    asyncio.run(run())


def test_digest_emits_once_on_eta_threshold_crossing(monkeypatch):
    monkeypatch.setenv("PENTACLE_LANE_DIGEST_S", "5")

    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", no_watch=True)
            await store.update_session("hosta", "root", pane_status="pane_alive")
            lead = await sessions.open("hosta", "lead", provider="shell", role="lead",
                                       no_watch=True, parent_stream_id="hosta:root")
            await store.update_session("hosta", "lead", status_card={
                "eta_set_at": "1970-01-01T00:01:40Z",
                "eta_at": "1970-01-01T00:02:10Z",
                "updated_at": "1970-01-01T00:01:40Z",
            })
            binding = ("hosta:root", root["session_generation"])
            obs = {"hosta:lead": {"session_generation": lead["session_generation"], "working": False}}
            obs["hosta:root"] = _live_root(root)
            for now in (100, 105, 110, 140):
                await store.evaluate_watch_wake(obs, now=now, root_binding=binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='lane_digest'"
            ).fetchone()[0]) == 1
            await store.evaluate_watch_wake(obs, now=145, root_binding=binding)
            bodies = await store.submit(lambda conn: [row[0] for row in conn.execute(
                "SELECT body FROM v2_outbound_notices WHERE kind='lane_digest' ORDER BY created_at"
            )])
            assert len(bodies) == 2
            assert match_message_envelope(bodies[0])["lanes"][0]["eta_overrun_50"] is False
            assert match_message_envelope(bodies[1])["lanes"][0]["eta_overrun_50"] is True
        finally:
            store.stop()

    asyncio.run(run())


def test_stale_generation_and_offline_root_defer_idle_notice():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", no_watch=True)
            await store.update_session("hosta", "root", pane_status="pane_alive")
            lead = await sessions.open("hosta", "lead", provider="shell", role="lead",
                                       no_watch=True, parent_stream_id="hosta:root")
            binding = ("hosta:root", root["session_generation"])
            obs = {"hosta:lead": {"session_generation": lead["session_generation"], "working": False}}
            obs["hosta:root"] = _live_root(root)
            await store.evaluate_watch_wake(obs, now=100, root_binding=binding)
            obs["hosta:lead"]["session_generation"] = "stale"
            await store.evaluate_watch_wake(obs, now=1300, root_binding=binding)
            obs["hosta:lead"]["session_generation"] = lead["session_generation"]
            await store.update_session("hosta", "root", offline_since_ts="1970-01-01T00:00:00Z")
            await store.evaluate_watch_wake(obs, now=2500, root_binding=binding)
            await store.update_session("hosta", "root", offline_since_ts=None)
            await store.evaluate_watch_wake(obs, now=2501, root_binding=binding)
            await store.evaluate_watch_wake(obs, now=3700, root_binding=binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 0
            await store.evaluate_watch_wake(obs, now=3701, root_binding=binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_tree_idle_and_changed_digest_journey():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", role="assistant", no_watch=True)
            await store.update_session("hosta", "root", pane_status="pane_alive")
            lead = await sessions.open("hosta", "lead", provider="shell", role="lead", no_watch=True,
                                       parent_stream_id="hosta:root")
            child = await sessions.open("hostb", "child", provider="shell", role="worker", no_watch=True,
                                        parent_stream_id="hosta:lead", visibility="hidden")
            observations = {
                "hosta:root": _live_root(root),
                "hosta:lead": {"session_generation": lead["session_generation"], "working": False},
                "hostb:child": {"session_generation": child["session_generation"], "working": False},
            }
            binding = ("hosta:root", root["session_generation"])
            await store.evaluate_watch_wake(observations, now=100, root_binding=binding)
            await store.evaluate_watch_wake(observations, now=1299, root_binding=binding)
            assert not await notices(store, "tree_idle")
            await store.evaluate_watch_wake(observations, now=1300, root_binding=binding)
            assert len(await notices(store, "tree_idle")) == 1
            await store.evaluate_watch_wake(observations, now=1900, root_binding=binding)
            assert len(await notices(store, "lane_digest")) == 1
            await store.evaluate_watch_wake(observations, now=3700, root_binding=binding)
            assert len(await notices(store, "lane_digest")) == 1
            await store.update_session("hosta", "lead", title="New title")
            await store.evaluate_watch_wake(observations, now=5500, root_binding=binding)
            assert len(await notices(store, "lane_digest")) == 2
        finally:
            store.stop()

    async def notices(store, kind):
        return await store.submit(lambda conn: [dict(row) for row in conn.execute(
            "SELECT * FROM v2_outbound_notices WHERE kind=? ORDER BY created_at", (kind,)
        )])

    asyncio.run(run())


def test_restart_keeps_fired_episode_and_digest_deadline(tmp_path):
    async def run():
        db = str(tmp_path / "fleet.db")
        store = Store(db)
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", no_watch=True)
            await store.update_session("hosta", "root", pane_status="pane_alive")
            lead = await sessions.open("hosta", "lead", provider="shell", role="lead",
                                       no_watch=True, parent_stream_id="hosta:root")
            binding = ("hosta:root", root["session_generation"])
            observations = {"hosta:lead": {
                "session_generation": lead["session_generation"], "working": False,
            }}
            observations["hosta:root"] = _live_root(root)
            for now in (100, 1300, 1900):
                await store.evaluate_watch_wake(observations, now=now, root_binding=binding)
        finally:
            store.stop()
        store = Store(db)
        store.start()
        try:
            for now in (1901, 3100, 3700):
                await store.evaluate_watch_wake(observations, now=now, root_binding=binding)
            counts = await store.submit(lambda conn: dict(conn.execute(
                "SELECT kind,COUNT(*) FROM v2_outbound_notices GROUP BY kind"
            ).fetchall()))
            assert counts == {"tree_idle": 1, "lane_digest": 1}
            await store.update_session("hosta", "lead", title="Changed after restart")
            await store.evaluate_watch_wake(observations, now=5500, root_binding=binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='lane_digest'"
            ).fetchone()[0]) == 2
        finally:
            store.stop()

    asyncio.run(run())


def test_rebind_rejects_old_root_notice_and_starts_new_root_episode():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            old_root = await sessions.open("hosta", "old-root", provider="shell", no_watch=True)
            new_root = await sessions.open("hosta", "new-root", provider="shell", no_watch=True)
            await store.update_session("hosta", "old-root", pane_status="pane_alive")
            await store.update_session("hosta", "new-root", pane_status="pane_alive")
            old_lead = await sessions.open("hosta", "old-lead", provider="shell", role="lead",
                                           no_watch=True, parent_stream_id="hosta:old-root")
            old_binding = ("hosta:old-root", old_root["session_generation"])
            new_binding = ("hosta:new-root", new_root["session_generation"])
            observations = {"hosta:old-lead": {
                "session_generation": old_lead["session_generation"], "working": False,
            }}
            observations["hosta:old-root"] = _live_root(old_root)
            observations["hosta:new-root"] = _live_root(new_root)
            await store.evaluate_watch_wake(observations, now=100, root_binding=old_binding)
            await store.evaluate_watch_wake(observations, now=1300, root_binding=old_binding)
            old_notice = await store.submit(lambda conn: dict(conn.execute(
                "SELECT * FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()))
            effective = [old_binding]
            wake = WatchWake(store, sessions, root_binding=lambda: effective[0])
            sessions.apply_live("hosta:old-root", online=True, pane_status="pane_alive")
            sessions.apply_live("hosta:new-root", online=True, pane_status="pane_alive")
            assert await wake.delivery_guard(old_notice) is None
            effective[0] = new_binding
            assert (await wake.delivery_guard(old_notice)).action == "terminal"
            new_lead = await sessions.open("hosta", "new-lead", provider="shell", role="lead",
                                           no_watch=True, parent_stream_id="hosta:new-root")
            observations["hosta:new-lead"] = {
                "session_generation": new_lead["session_generation"], "working": False,
            }
            await store.evaluate_watch_wake(observations, now=1301, root_binding=new_binding)
            await store.evaluate_watch_wake(observations, now=2501, root_binding=new_binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 2
        finally:
            store.stop()

    asyncio.run(run())


def test_durable_hot_rebind_moves_notice_root_while_old_root_remains_open():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            old_root = await sessions.open(
                "hosta", "old-root", provider="codex", role="assistant", no_watch=True,
                pane_status="pane_alive", effective_model="gpt-6-sol", effective_effort="high",
            )
            new_root = await sessions.open(
                "hosta", "new-root", provider="codex", role="assistant", no_watch=True,
                pane_status="pane_alive", effective_model="gpt-6-sol", effective_effort="high",
            )
            for sid in ("hosta:old-root", "hosta:new-root"):
                sessions.apply_live(sid, online=True, pane_status="pane_alive")
            old_lead = await sessions.open(
                "hosta", "old-lead", provider="shell", role="lead", no_watch=True,
                parent_stream_id="hosta:old-root",
            )
            sessions.apply_live("hosta:old-lead", working=False, capture_liveness="idle",
                                capture_generation=old_lead["session_generation"])
            config = AssistantCompositeConfig.from_env({
                "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
                "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": "hosta:assistant",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": "hosta:old-root",
                "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": old_root["session_generation"],
            })
            composite = AssistantComposite(store, config=config)
            await composite.load_binding()
            current = [100]
            watch = WatchWake(
                store, sessions, clock=lambda: current[0],
                root_binding=lambda: (
                    (composite.config.direct_primary_stream_id,
                     composite.config.direct_primary_generation)
                    if composite.config.direct_primary else None
                ),
            )
            await watch.tick()
            current[0] = 1300
            await watch.tick()
            old_notice = await store.submit(lambda conn: dict(conn.execute(
                "SELECT * FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()))
            assert old_notice["recipient_stream_id"] == "hosta:old-root"
            from test_assistant_hot_rebind import record_handoff_proof
            await record_handoff_proof(store, *(f'{r["host"]}:{r["session_name"]}' for r in (new_root, old_root)))
            receipt = await composite.rebind({
                "type": "assistant.rebind", "request_id": "move-notice-root",
                "expected_revision": 0, "target_stream_id": "hosta:new-root", "clear": False,
            }, actor_stream_id="hosta:new-root")
            assert receipt["new_binding"]["generation"] == new_root["session_generation"]
            assert composite.config.direct_primary_stream_id == "hosta:new-root"
            assert (await watch.delivery_guard(old_notice)).action == "terminal"
            assert (await store.fetch_session("hosta", "old-root"))["status"] == "open"
            new_lead = await sessions.open(
                "hosta", "new-lead", provider="shell", role="lead", no_watch=True,
                parent_stream_id="hosta:new-root",
            )
            sessions.apply_live("hosta:new-lead", working=False, capture_liveness="idle",
                                capture_generation=new_lead["session_generation"])
            current[0] = 1301
            await watch.tick()
            current[0] = 2501
            await watch.tick()
            targets = await store.submit(lambda conn: [row[0] for row in conn.execute(
                "SELECT recipient_stream_id FROM v2_outbound_notices WHERE kind='tree_idle' ORDER BY created_at"
            )])
            assert targets == ["hosta:old-root", "hosta:new-root"]
        finally:
            store.stop()

    asyncio.run(run())


def test_watch_tick_requires_current_generation_capture_before_idle():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", no_watch=True)
            await store.update_session("hosta", "root", pane_status="pane_alive")
            sessions.apply_live("hosta:root", online=True, pane_status="pane_alive")
            lead = await sessions.open("hosta", "lead", provider="shell", role="lead",
                                       no_watch=True, parent_stream_id="hosta:root")
            current = [100]
            wake = WatchWake(
                store, sessions, clock=lambda: current[0],
                root_binding=lambda: ("hosta:root", root["session_generation"]),
            )
            await wake.tick()
            current[0] = 1300
            await wake.tick()
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 0
            sessions.apply_live("hosta:lead", working=False, local_mirror=True,
                                mirror_generation=lead["session_generation"],
                                capture_liveness="idle",
                                capture_generation=lead["session_generation"])
            remote = await sessions.open("hostb", "child", provider="shell", role="worker",
                                         no_watch=True, parent_stream_id="hosta:lead")
            sessions.apply_live("hostb:child", working=False, capture_liveness="idle",
                                capture_generation="stale")
            current[0] = 1301
            await wake.tick()
            current[0] = 2501
            await wake.tick()
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 0
            sessions.apply_live("hostb:child", working=False, capture_liveness="idle",
                                capture_generation=remote["session_generation"])
            current[0] = 2502
            await wake.tick()
            current[0] = 3702
            await wake.tick()
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 1
        finally:
            store.stop()

    asyncio.run(run())


def test_local_mirror_without_capture_does_not_start_idle_clock():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", no_watch=True)
            await store.update_session("hosta", "root", pane_status="pane_alive")
            sessions.apply_live("hosta:root", online=True, pane_status="pane_alive")
            lead = await sessions.open("hosta", "lead", provider="shell", role="lead",
                                       no_watch=True, parent_stream_id="hosta:root")
            sessions.apply_live("hosta:lead", working=False, local_mirror=True,
                                mirror_generation=lead["session_generation"])
            current = [100]
            wake = WatchWake(store, sessions, clock=lambda: current[0],
                             root_binding=lambda: ("hosta:root", root["session_generation"]))
            await wake.tick()
            current[0] = 1300
            await wake.tick()
            assert not await notices(store, "tree_idle")
            sessions.apply_live("hosta:lead", working=False, capture_liveness="idle",
                                capture_generation=lead["session_generation"])
            current[0] = 1301
            await wake.tick()
            current[0] = 2501
            await wake.tick()
            assert len(await notices(store, "tree_idle")) == 1
        finally:
            store.stop()

    async def notices(store, kind):
        return await store.submit(lambda conn: list(conn.execute(
            "SELECT notice_id FROM v2_outbound_notices WHERE kind=?", (kind,)
        )))

    asyncio.run(run())


def test_digest_sequence_survives_last_lane_closing_and_reentry(monkeypatch):
    monkeypatch.setenv("PENTACLE_LANE_DIGEST_S", "5")

    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", no_watch=True)
            await store.update_session("hosta", "root", pane_status="pane_alive")
            first = await sessions.open("hosta", "lead", provider="shell", role="lead",
                                        no_watch=True, parent_stream_id="hosta:root")
            binding = ("hosta:root", root["session_generation"])
            observed = {"hosta:lead": {"session_generation": first["session_generation"],
                                       "working": False}}
            observed["hosta:root"] = _live_root(root)
            await store.evaluate_watch_wake(observed, now=100, root_binding=binding)
            await store.evaluate_watch_wake(observed, now=105, root_binding=binding)
            await store.mark_closed("hosta", "lead", closed_at="1970-01-01T00:01:46Z",
                                    pane_status="pane_dead")
            await store.evaluate_watch_wake({"hosta:root": _live_root(root)}, now=106,
                                            root_binding=binding)
            second = await sessions.open("hosta", "lead", provider="shell", role="lead",
                                         no_watch=True, parent_stream_id="hosta:root")
            assert second["session_generation"] != first["session_generation"]
            observed["hosta:lead"]["session_generation"] = second["session_generation"]
            await store.evaluate_watch_wake(observed, now=107, root_binding=binding)
            await store.evaluate_watch_wake(observed, now=112, root_binding=binding)
            ids = await store.submit(lambda conn: [row[0] for row in conn.execute(
                "SELECT notice_id FROM v2_outbound_notices WHERE kind='lane_digest' ORDER BY created_at"
            )])
            assert len(ids) == 2 and ids[0] != ids[1]
        finally:
            store.stop()

    asyncio.run(run())


def test_unknown_root_pane_defers_evaluation_and_queued_delivery():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", no_watch=True)
            lead = await sessions.open("hosta", "lead", provider="shell", role="lead",
                                       no_watch=True, parent_stream_id="hosta:root")
            binding = ("hosta:root", root["session_generation"])
            observed = {"hosta:lead": {"session_generation": lead["session_generation"],
                                       "working": False}}
            await store.evaluate_watch_wake(observed, now=100, root_binding=binding)
            await store.evaluate_watch_wake(observed, now=1300, root_binding=binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 0
            await store.update_session("hosta", "root", pane_status="pane_alive")
            observed["hosta:root"] = {"session_generation": root["session_generation"],
                                      "online": False, "pane_status": "pane_alive"}
            await store.evaluate_watch_wake(observed, now=1301, root_binding=binding)
            await store.evaluate_watch_wake(observed, now=2501, root_binding=binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 0
            observed["hosta:root"]["online"] = True
            await store.evaluate_watch_wake(observed, now=2502, root_binding=binding)
            await store.evaluate_watch_wake(observed, now=3702, root_binding=binding)
            notice = await store.submit(lambda conn: dict(conn.execute(
                "SELECT * FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()))
            sessions.apply_live("hosta:root", online=True, pane_status="pane_alive")
            await store.update_session("hosta", "root", pane_status="pane_unknown")
            decision = await WatchWake(store, sessions, root_binding=lambda: binding).delivery_guard(notice)
            assert decision is not None and decision.action == "retry"
            await store.update_session("hosta", "root", pane_status="pane_alive")
            sessions.apply_live("hosta:root", online=False, pane_status="pane_alive")
            decision = await WatchWake(store, sessions, root_binding=lambda: binding).delivery_guard(notice)
            assert decision is not None and decision.action == "retry"
        finally:
            store.stop()

    asyncio.run(run())


def test_root_offline_gap_restarts_unfired_idle_interval():
    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", no_watch=True)
            await store.update_session("hosta", "root", pane_status="pane_alive")
            lead = await sessions.open("hosta", "lead", provider="shell", role="lead",
                                       no_watch=True, parent_stream_id="hosta:root")
            binding = ("hosta:root", root["session_generation"])
            observed = {"hosta:root": _live_root(root),
                        "hosta:lead": {"session_generation": lead["session_generation"],
                                       "working": False}}
            await store.evaluate_watch_wake(observed, now=100, root_binding=binding)
            observed["hosta:root"]["online"] = False
            await store.evaluate_watch_wake(observed, now=600, root_binding=binding)
            observed["hosta:root"]["online"] = True
            await store.evaluate_watch_wake(observed, now=1300, root_binding=binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 0
            await store.evaluate_watch_wake(observed, now=2499, root_binding=binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 0
            await store.evaluate_watch_wake(observed, now=2500, root_binding=binding)
            assert await store.submit(lambda conn: conn.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='tree_idle'"
            ).fetchone()[0]) == 1
        finally:
            store.stop()

    asyncio.run(run())


async def _notice_trim_fleet(store):
    sessions = assemble_sessions(store, local_host="fixture")
    root = await sessions.open("fixture", "root", provider="shell", role="assistant", no_watch=True)
    await store.update_session("fixture", "root", pane_status="pane_alive")
    lead = await sessions.open("fixture", "lead", provider="shell", role="lead", no_watch=True,
                               parent_stream_id="fixture:root")
    obs = {"fixture:root": _live_root(root),
           "fixture:lead": {"session_generation": lead["session_generation"], "working": True}}
    binding = ("fixture:root", root["session_generation"])
    await store.evaluate_watch_wake(obs, now=100, root_binding=binding)
    await store.evaluate_watch_wake(obs, now=1900, root_binding=binding)
    return obs, binding


def test_notice_trim_working_only_does_not_repeat(monkeypatch):
    async def run():
        store = Store(":memory:"); store.start()
        try:
            obs, binding = await _notice_trim_fleet(store)
            for now, working in ((3700, False), (5500, None), (7300, True)):
                obs["fixture:lead"]["working"] = working
                await store.evaluate_watch_wake(obs, now=now, root_binding=binding)
            rows = await store.submit(lambda c: list(c.execute(
                "SELECT body FROM v2_outbound_notices WHERE kind='lane_digest'")))
            assert len(rows) == 1
            assert match_message_envelope(rows[0][0])["lanes"][0]["working"] is True
            await store.update_session("fixture", "lead", title="Changed durable status")
            obs["fixture:lead"]["working"] = False
            await store.evaluate_watch_wake(obs, now=9100, root_binding=binding)
            rows = await store.submit(lambda c: list(c.execute(
                "SELECT body FROM v2_outbound_notices WHERE kind='lane_digest' ORDER BY created_at")))
            assert len(rows) == 2
            assert match_message_envelope(rows[-1][0])["lanes"][0]["working"] is False
        finally: store.stop()
    monkeypatch.setenv("PENTACLE_TREE_IDLE_S", "0")
    asyncio.run(run())


@pytest.mark.parametrize("disposition", ["pending", "delivered", "terminal", "absent"])
def test_notice_trim_restart_recovers_only_undelivered_terminal(tmp_path, monkeypatch, disposition):
    async def run():
        store = Store(str(tmp_path / "fleet.db")); store.start()
        try:
            obs, binding = await _notice_trim_fleet(store)
            def dispose(c):
                with c:
                    if disposition == "delivered":
                        c.execute("UPDATE v2_outbound_notices SET delivered_at='2026-10-12T00:00:00Z' WHERE kind='lane_digest'")
                    elif disposition == "terminal":
                        c.execute("UPDATE v2_outbound_notices SET terminal_at='2026-10-12T00:00:00Z',terminal_reason='persisted_suppressed' WHERE kind='lane_digest'")
                    elif disposition == "absent":
                        c.execute("DELETE FROM v2_outbound_notices WHERE kind='lane_digest'")
            await store.submit(dispose)
            store.stop(); store.start()
            await store.evaluate_watch_wake(obs, now=3700, root_binding=binding)
            sequence = await store.submit(lambda c: c.execute(
                "SELECT sequence FROM v2_fleet_digest_state WHERE root=? AND root_generation=?", binding).fetchone()[0])
            assert sequence == (2 if disposition in {"terminal", "absent"} else 1)
            pending = await store.submit(lambda c: c.execute(
                "SELECT COUNT(*) FROM v2_outbound_notices WHERE kind='lane_digest' AND terminal_at IS NULL AND delivered_at IS NULL").fetchone()[0])
            assert pending == (0 if disposition == "delivered" else 1)
        finally: store.stop()
    monkeypatch.setenv("PENTACLE_TREE_IDLE_S", "0")
    asyncio.run(run())


def test_notice_trim_enqueue_failure_does_not_advance_digest(monkeypatch):
    import store_watch_wake
    async def run():
        store = Store(":memory:"); store.start()
        try:
            obs, binding = await _notice_trim_fleet(store)
            await store.update_session("fixture", "lead", title="New material")
            before = await store.submit(lambda c: tuple(c.execute(
                "SELECT next_due,last_hash,sequence FROM v2_fleet_digest_state").fetchone()))
            insert = store_watch_wake._insert_outbound_notice_conn
            def fail(*args, **kwargs): raise RuntimeError("synthetic insert failure")
            monkeypatch.setattr(store_watch_wake, "_insert_outbound_notice_conn", fail)
            await store.evaluate_watch_wake(obs, now=3700, root_binding=binding)
            after = await store.submit(lambda c: tuple(c.execute(
                "SELECT next_due,last_hash,sequence FROM v2_fleet_digest_state").fetchone()))
            assert after == before
            monkeypatch.setattr(store_watch_wake, "_insert_outbound_notice_conn", insert)
            await store.evaluate_watch_wake(obs, now=3700, root_binding=binding)
            assert await store.submit(lambda c: c.execute(
                "SELECT sequence FROM v2_fleet_digest_state").fetchone()[0]) == 2
        finally: store.stop()
    monkeypatch.setenv("PENTACLE_TREE_IDLE_S", "0")
    asyncio.run(run())


def test_publisher_revision_alert_reaches_front_desk_digest(monkeypatch, tmp_path):
    from test_work_lane_goals import reconcile, scanner

    monkeypatch.setenv("PENTACLE_LANE_DIGEST_S", "5")

    async def run():
        store = Store()
        store.start()
        try:
            sessions = assemble_sessions(store, local_host="hosta")
            root = await sessions.open("hosta", "root", provider="shell", role="assistant", no_watch=True)
            await store.update_session("hosta", "root", pane_status="pane_alive")
            binding = ("hosta:root", root["session_generation"])
            observations = {"hosta:root": _live_root(root)}
            store.lane_publisher_root = tmp_path
            (tmp_path / "work").mkdir()
            source = scanner(tmp_path)
            await store.evaluate_watch_wake(observations, now=100, root_binding=binding)
            for sweep in range(1, 5):
                await reconcile(store, source)
                await store.evaluate_watch_wake(observations, now=100 + 5 * sweep, root_binding=binding)
            notices = await store.submit(lambda conn: conn.execute(
                "SELECT recipient_stream_id, body FROM v2_outbound_notices "
                "WHERE kind='lane_digest' ORDER BY created_at").fetchall())
            assert [row[0] for row in notices] == ["hosta:root", "hosta:root"]
            first, stalled = [match_message_envelope(row[1]) for row in notices]
            assert "lane_alerts" not in first
            assert stalled["lane_alerts"] == [{"cause": "publisher_revision_unavailable"}]
        finally:
            store.stop()

    asyncio.run(run())
