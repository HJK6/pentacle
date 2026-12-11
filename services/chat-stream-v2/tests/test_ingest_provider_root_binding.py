"""Provider-root binding, lifecycle transfer and restart regression matrix."""
import asyncio
import json
import os
from pathlib import Path
import pytest
import ingest as module
from ingest import Ingest,_StreamIngest,_close_stream
from sessions import Sessions
from main import assemble_sessions,attach_ingest_reactions
from store import Store

BIRTH="Wed Sep 9 11:00:00 2026"
PID="8123"
EXE="/provider/codex"
FIXTURES=Path(__file__).parent/"fixtures"
PARALLEL_ROLLOUT_CASES=json.loads(
    (FIXTURES/"codex_parallel_rollouts.v1.json").read_text()
)["cases"]


def test_existing_database_gains_only_empty_observer_authority(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    async def seed():
        store = Store(str(path)); store.start()
        try:
            await store.open_session("h", "legacy", provider="codex", pane_pid=PID)
        finally:
            store.stop()
    asyncio.run(seed())
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE sessions DROP COLUMN observer_binding")
    async def check():
        store = Store(str(path)); store.start()
        try:
            row = await store.fetch_session("h", "legacy")
            assert row["status"] == "open" and row["pane_pid"] == PID
            assert row.get("observer_binding") is None
        finally:
            store.stop()
    asyncio.run(check())
    asyncio.run(check())  # Additive migration is idempotent; no proof backfill.


def write_log(path,identity="native-a",turn="one",source="cli",model=None,effort="high"):
    path.parent.mkdir(parents=True,exist_ok=True)
    records=[{"type":"session_meta","timestamp":"2026-09-09T16:19:32Z","payload":{
        "id":identity,"source":source,"originator":"codex-tui","cli_version":"0.157.1",
        "cwd":"/synthetic/workspace"}}]
    if model:
        records.append({"type":"turn_context","timestamp":"2026-09-09T16:19:33Z",
            "payload":{"model":model,"effort":effort}})
    records.append({"type":"response_item","timestamp":"2026-09-09T16:20:00Z",
        "payload":{"type":"message","id":turn,"role":"user",
                   "content":[{"type":"input_text","text":"Operator goal "+turn}]}})
    path.write_text("".join(json.dumps(record)+"\n" for record in records))


class Harness:
    def __init__(self,store,monkeypatch,path,provider="codex"):
        self.store=store; self.sessions=assemble_sessions(store,local_host="h"); self.provider=provider
        self.path=path;self.pid=PID;self.birth=BIRTH;self.command=EXE
        self.descriptors=[(PID,"12","w",path)];self.calls=[]
        async def record(pid):
            return {"pid":int(pid),"uid":os.getuid(),"start_id":self.birth,"command":self.command}
        async def execute(*args):
            self.calls.append(args)
            return 0,"\n".join(f"p{pid}\nf{fd}\na{access}\ntREG\nD{hex(path.stat().st_dev)}\ni{path.stat().st_ino}\nn{path}" for pid,fd,access,path in self.descriptors)
        monkeypatch.setattr(module,"process_record",record)
        monkeypatch.setattr(module,"_exec",execute)
    async def pane_pid(self,name):return self.pid
    async def open(self, account_binding=None):
        assert await self.store.reserve_stream_id("h","v2-root",ttl_s=60,request_id="spawn",nonce="nonce")
        assert await self.store.record_spawn_intent("h","v2-root",{"open_fields":{"session_generation":"gen-a"}},request_id="spawn",nonce="nonce")
        assert await self.store.commit_tmux_created_fenced("h","v2-root",request_id="spawn",nonce="nonce",pane_pid=PID,pane_started_at=BIRTH)
        await self.sessions.open("h","v2-root",fence="spawn",provider=self.provider,pane_pid=PID,
            created_at="2026-09-09T16:19:32Z",session_generation="gen-a",observer_binding={"executable":EXE},
            **({"account_binding": account_binding} if account_binding is not None else {}))
        assert await self.store.release_stream_id_fenced("h","v2-root","spawn")
    def ingest(self):
        return attach_ingest_reactions(Ingest(self.store,self.sessions,self,lambda frame:asyncio.sleep(0),local_host="h",recent_limit=500))
    async def run(self,ingest,state):
        return await ingest._ingest_stream(self.sessions.get("h:v2-root"),state,500)


@pytest.mark.parametrize("case",PARALLEL_ROLLOUT_CASES,ids=lambda case:case["id"])
def test_codex_parallel_primary_and_guardian_binds_interactive_rollout(tmp_path,monkeypatch,case):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            primary=tmp_path/".codex"/"sessions"/f"{case['id']}-primary.jsonl"
            guardian=primary.with_name(f"{case['id']}-guardian.jsonl")
            write_log(primary,identity=f"{case['id']}-primary",turn="operator",source=case["primary_source"],
                      model=case["model"],effort=case["reasoning_effort"])
            write_log(guardian,identity=f"{case['id']}-guardian",turn="sidechain",source=case["subagent_source"],
                      model=case["model"],effort=case["reasoning_effort"])
            h=Harness(store,monkeypatch,primary);await h.open()
            await store.update_session("h","v2-root",bootstrap_state="starting")
            await h.sessions.refresh()
            h.descriptors=[(PID,"12","w",primary),(PID,"13","w",guardian)]

            assert await h.run(h.ingest(),state)==1
            row=await store.fetch_session("h","v2-root")
            assert row["observer_binding"]["transcript"]["path"]==str(primary)
            assert row["observer_binding"]["transcript"]["session_id"]==f"{case['id']}-primary"
            tail=await store.fetch_session_event_tail("h:v2-root",limit=500)
            assert [event["kind"] for event in tail]==["USER"]
            assert "Operator goal operator" in tail[0]["text"]
            assert all("sidechain" not in json.dumps(event) for event in tail)
            projected=next(row for row in h.sessions.list_open() if row["stream_id"]=="h:v2-root")
            assert projected["bootstrap_state"]=="started"
        finally:
            _close_stream(state)
            assert state.fd is None
            store.stop()
    asyncio.run(run())


def test_codex_parallel_primary_and_spawned_worker_binds_interactive_rollout(tmp_path,monkeypatch):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            primary=tmp_path/".codex"/"sessions"/"primary.jsonl"
            worker=primary.with_name("worker.jsonl")
            write_log(primary,identity="primary",turn="operator",source="cli",model="gpt-6-sol")
            write_log(worker,identity="worker",turn="sidechain",
                      source={"subagent":{"thread_spawn":{"parent_thread_id":"primary","depth":1,
                                                             "agent_path":"/root/helper"}}},
                      model="gpt-6-sol")
            h=Harness(store,monkeypatch,primary);await h.open()
            await store.update_session("h","v2-root",bootstrap_state="starting")
            await h.sessions.refresh()
            h.descriptors=[(PID,"12","w",primary),(PID,"13","w",worker)]

            assert await h.run(h.ingest(),state)==1
            row=await store.fetch_session("h","v2-root")
            assert row["observer_binding"]["transcript"]["path"]==str(primary)
            assert row["observer_binding"]["transcript"]["session_id"]=="primary"
            tail=await store.fetch_session_event_tail("h:v2-root",limit=500)
            assert [event["kind"] for event in tail]==["USER"]
            assert "Operator goal operator" in tail[0]["text"]
            assert all("sidechain" not in json.dumps(event) for event in tail)
            projected=next(row for row in h.sessions.list_open() if row["stream_id"]=="h:v2-root")
            assert projected["bootstrap_state"]=="started"
        finally:
            _close_stream(state)
            assert state.fd is None
            store.stop()
    asyncio.run(run())


def test_codex_parallel_two_interactive_rollouts_remain_ambiguous(tmp_path,monkeypatch):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            primary=tmp_path/".codex"/"sessions"/"primary.jsonl"
            foreign=primary.with_name("foreign.jsonl")
            write_log(primary,identity="primary",source="cli",model="gpt-6-sol")
            write_log(foreign,identity="foreign",source="cli",model="gpt-6-sol")
            h=Harness(store,monkeypatch,primary);await h.open()
            h.descriptors=[(PID,"12","w",primary),(PID,"13","w",foreign)]
            assert await h.run(h.ingest(),state)==0
            assert (await store.fetch_session("h","v2-root"))["observer_binding"].get("transcript") is None
            assert await store.fetch_session_event_tail("h:v2-root",limit=500)==[]
            assert state.fd is None
        finally:
            _close_stream(state)
            assert state.fd is None
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("case",["subagent_only","malformed_header"])
def test_codex_first_bind_rejects_noninteractive_or_unreadable_rollout(tmp_path,monkeypatch,case):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            path=tmp_path/".codex"/"sessions"/"candidate.jsonl"
            if case=="subagent_only":
                write_log(path,source={"subagent":{"other":"guardian"}},model="gpt-6-astra")
            else:
                path.parent.mkdir(parents=True,exist_ok=True)
                path.write_text('{"type":"session_meta","payload":')
            h=Harness(store,monkeypatch,path);await h.open()
            assert await h.run(h.ingest(),state)==0
            assert (await store.fetch_session("h","v2-root"))["observer_binding"].get("transcript") is None
            assert await store.fetch_session_event_tail("h:v2-root",limit=500)==[]
            assert state.fd is None
        finally:
            _close_stream(state)
            assert state.fd is None
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("case",["readonly","helper","ambiguous","wrong_command","pid_reuse","missing_birth"])
def test_first_bind_rejects_unproven_sources(tmp_path,monkeypatch,case):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            path=tmp_path/".codex"/"sessions"/"a.jsonl";write_log(path)
            h=Harness(store,monkeypatch,path);await h.open()
            if case=="readonly":h.descriptors=[(PID,"12","r",path)]
            if case=="helper":h.descriptors=[("9000","12","w",path)]
            if case=="ambiguous":
                other=path.with_name("b.jsonl");write_log(other,"native-b")
                h.descriptors.append((PID,"13","w",other))
            if case=="wrong_command":h.command="/helper --provider "+EXE
            if case=="pid_reuse":h.birth="Wed Sep 9 11:00:01 2026"
            if case=="missing_birth":
                await store.update_session("h","v2-root",observer_binding=None)
                await h.sessions.refresh()
            assert await h.run(h.ingest(),state)==0
            assert await store.fetch_session_event_tail("h:v2-root",limit=500)==[]
        finally:_close_stream(state);store.stop()
    asyncio.run(run())


def test_named_account_root_retains_all_process_and_inode_fences(tmp_path, monkeypatch):
    async def run():
        store = Store(":memory:"); store.start(); state = _StreamIngest()
        try:
            home = tmp_path / "named" / "first"
            path = home / "sessions" / "native.jsonl"; write_log(path)
            account = {"provider": "codex", "host": "h", "alias": "ours", "generation": "first",
                       "home": str(home), "transcript_root": str(home / "sessions")}
            h = Harness(store, monkeypatch, path); await h.open(account)
            assert await h.run(h.ingest(), state) == 1
            _close_stream(state); state = _StreamIngest()
            foreign = tmp_path / "other-home" / "sessions" / "native.jsonl"; write_log(foreign, "foreign")
            h.descriptors = [(PID, "12", "w", foreign)]
            # A stored native path is not re-bound to a different account's
            # writer even when the PID and binary still match.
            assert await h.run(h.ingest(), state) == 0  # original anchor is retained and deduplicated
            assert (await store.fetch_session("h", "v2-root"))["account_binding"] == account
            assert all(event.get("session_id") != "foreign" for event in await store.fetch_session_event_tail("h:v2-root", limit=500))
        finally: _close_stream(state); store.stop()
    asyncio.run(run())


def test_binding_survives_reservation_release_writer_gap_and_restart(tmp_path,monkeypatch):
    async def run():
        db=tmp_path/"sessions.db";store=Store(db);store.start();state=_StreamIngest()
        try:
            path=tmp_path/".codex"/"sessions"/"a.jsonl";write_log(path)
            h=Harness(store,monkeypatch,path);await h.open()
            alias=path.with_name("alias.jsonl");os.link(path,alias)
            h.descriptors.append((PID,"13","w",alias))
            assert await h.run(h.ingest(),state)==1
            row=await store.fetch_session("h","v2-root")
            assert row["observer_binding"]["generation"]=="gen-a"
            assert row["observer_binding"]["pane_started_at"]==BIRTH
            assert row["observer_binding"]["transcript"]["session_id"]=="native-a"
            assert await store.reservations(include_expired=True)==[]
            _close_stream(state);store.stop()
            store=Store(db);store.start();h.store=store;h.sessions=assemble_sessions(store,local_host="h");await h.sessions.refresh()
            h.descriptors=[];state=_StreamIngest()
            with path.open("a") as log:
                log.write(json.dumps({"type":"response_item","timestamp":"2026-09-09T16:21:00Z",
                    "payload":{"type":"message","id":"two","role":"user","content":[{"type":"input_text","text":"Second goal"}]}})+"\n")
            h.calls.clear()
            assert await h.run(h.ingest(),state)==1
            assert h.calls==[],"durable binding must not require a current writer"
            assert len(await store.fetch_session_event_tail("h:v2-root",limit=500))==2
        finally:_close_stream(state);store.stop()
    asyncio.run(run())


def test_codex_native_child_descriptor_is_admitted(tmp_path,monkeypatch):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            path=tmp_path/".codex"/"sessions"/"child.jsonl";write_log(path)
            h=Harness(store,monkeypatch,path);await h.open()
            h.descriptors=[("9000","12","w",path)]
            async def tree(root_pid):
                assert root_pid==PID
                return [PID,"9000"]
            monkeypatch.setattr(module,"process_tree",tree)
            assert await h.run(h.ingest(),state)==1
            assert len(await store.fetch_session_event_tail("h:v2-root",limit=500))==1
            row=await store.fetch_session("h","v2-root")
            assert row["observer_binding"]["transcript"]["path"]==str(path)
        finally:_close_stream(state);store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("change",["unproven_start","native","inode","generation"])
def test_binding_revokes_on_identity_change(tmp_path,monkeypatch,change):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            path=tmp_path/".codex"/"sessions"/"a.jsonl";write_log(path)
            h=Harness(store,monkeypatch,path);await h.open();ingest=h.ingest()
            assert await h.run(ingest,state)==1
            if change=="unproven_start":
                h.birth="Wed Sep 9 11:00:01 2026"
                h.descriptors=[]  # Changed start needs current writer proof even with an anchor.
            if change=="native":write_log(path,"native-b","foreign")
            if change=="inode":
                other=path.with_name("replacement");write_log(other,"native-b","foreign");os.replace(other,path)
            if change=="generation":
                await store.update_session("h","v2-root",status="closed")
                await h.sessions.open("h","v2-root",provider="codex",pane_pid=PID,session_generation="gen-b")
            assert await h.run(ingest,state)==0
            assert await h.run(h.ingest(),_StreamIngest())==0
            tail=await store.fetch_session_event_tail("h:v2-root",limit=500)
            assert all(event.get("session_id")!="native-b" for event in tail)
        finally:_close_stream(state);store.stop()
    asyncio.run(run())


def test_first_open_cannot_follow_replaced_descriptor_path(tmp_path,monkeypatch):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            path=tmp_path/".codex"/"sessions"/"a.jsonl";write_log(path)
            h=Harness(store,monkeypatch,path);await h.open()
            original=module._open_descriptor
            def replace_before_open(name):
                other=path.with_name("other");write_log(other,"foreign","foreign");os.replace(other,path)
                return original(name)
            monkeypatch.setattr(module,"_open_descriptor",replace_before_open)
            assert await h.run(h.ingest(),state)==0
            assert await store.fetch_session_event_tail("h:v2-root",limit=500)==[]
        finally:_close_stream(state);store.stop()
    asyncio.run(run())


def test_reopen_between_read_and_admission_does_not_restamp_old_batch(tmp_path,monkeypatch):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            path=tmp_path/".codex"/"sessions"/"a.jsonl";write_log(path)
            h=Harness(store,monkeypatch,path);await h.open()
            original=store.fetch_open_session_lifecycle
            async def reopen(sid,**kwargs):
                await store.update_session("h","v2-root",status="closed")
                await h.sessions.open("h","v2-root",provider="codex",pane_pid=PID,session_generation="gen-b")
                return await original(sid,**kwargs)
            monkeypatch.setattr(store,"fetch_open_session_lifecycle",reopen)
            assert await h.run(h.ingest(),state)==0
            assert await store.fetch_session_event_tail("h:v2-root",limit=500)==[]
        finally:_close_stream(state);store.stop()
    asyncio.run(run())


NEWPID="9099"
NEWBIRTH="Wed Sep 9 12:34:56 2026"


def _append_turn(path,turn,stamp="2026-09-09T16:22:00Z"):
    with path.open("a") as log:
        log.write(json.dumps({"type":"response_item","timestamp":stamp,
            "payload":{"type":"message","id":turn,"role":"user",
                       "content":[{"type":"input_text","text":"Operator goal "+turn}]}})+"\n")


async def _first_bind(h,store,state):
    """Bind the transcript once, then simulate an in-place provider replacement:
    same rollout inode/session, SAME generation, new pane process; the reconciler
    has refreshed sessions.pane_pid to the new pane while observer_binding still
    names the process minted at spawn."""
    assert await h.run(h.ingest(),state)==1
    h.pid=NEWPID;h.birth=NEWBIRTH
    h.descriptors=[(NEWPID,"12","w",h.path)]
    await store.update_session("h","v2-root",pane_pid=NEWPID)
    await h.sessions.refresh()


def test_inplace_same_rollout_replacement_rebinds_and_recovers_gap(tmp_path,monkeypatch):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            path=tmp_path/".codex"/"sessions"/"a.jsonl";write_log(path)
            h=Harness(store,monkeypatch,path);await h.open()
            await _first_bind(h,store,state)
            before=await store.fetch_session_event_tail("h:v2-root",limit=500)
            assert len(before)==1
            _append_turn(path,"two")
            # Same generation, same rollout, proven new pane → rebind + ingest the
            # gap. Before the fix _provider_root rejects on the stale binding PID
            # and the stream is closed every pass, freezing server history.
            assert await h.run(h.ingest(),state)==1
            binding=(await store.fetch_session("h","v2-root"))["observer_binding"]
            assert binding["pane_pid"]==NEWPID and binding["pane_started_at"]==NEWBIRTH
            assert binding["generation"]=="gen-a"
            assert binding["transcript"]["session_id"]=="native-a"
            tail=await store.fetch_session_event_tail("h:v2-root",limit=500)
            assert len(tail)==2,"gap turn recovered under the rebound pane"
            # Replay-from-start on the same rollout must not duplicate the pre-gap
            # event (durable identity dedup).
            assert len(tail)==len({json.dumps(e.get("raw",{}).get("jsonl_record_uuid")) +
                                   str(e.get("raw",{}).get("jsonl_event_index")) for e in tail})
            # Fresh ongoing ingestion continues under the rebound pane.
            _append_turn(path,"three",stamp="2026-09-09T16:23:00Z")
            assert await h.run(h.ingest(),state)==1
            assert len(await store.fetch_session_event_tail("h:v2-root",limit=500))==3
        finally:_close_stream(state);store.stop()
    asyncio.run(run())


def test_inplace_rebind_refuses_cross_generation_binding(tmp_path,monkeypatch):
    """A binding whose generation no longer matches the row must never be
    within-generation rebound — that is the normal reset/first-bind path's job.
    (A real generation change rebuilds the binding and drops the transcript;
    here we prove the guard directly with a mismatched-but-anchored binding.)"""
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            path=tmp_path/".codex"/"sessions"/"a.jsonl";write_log(path)
            h=Harness(store,monkeypatch,path);await h.open()
            await _first_bind(h,store,state)
            row=dict(h.sessions.get("h:v2-root"));row["session_generation"]="gen-b"
            assert isinstance(row["observer_binding"].get("transcript"),dict)
            assert row["observer_binding"]["generation"]=="gen-a"
            out=await h.ingest()._maybe_rebind_observer_pane(row,"v2-root")
            assert out is row,"cross-generation rebind must not fire"
            assert (await store.fetch_session("h","v2-root"))["observer_binding"]["pane_pid"]==PID
        finally:_close_stream(state);store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("case",["dead_pid","wrong_command","wrong_uid","ambiguous",
                                 "foreign_inode","foreign_session","tmux_mismatch",
                                 "no_transcript","cas_lost"])
def test_inplace_rebind_refuses_unproven_replacement(tmp_path,monkeypatch,case):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            path=tmp_path/".codex"/"sessions"/"a.jsonl";write_log(path)
            h=Harness(store,monkeypatch,path)
            if case=="no_transcript":
                # Never let the first transcript bind, so there is no proven
                # rollout anchor to rebind against.
                await h.open()
                await store.update_session("h","v2-root",pane_pid=NEWPID)
                h.pid=NEWPID;h.birth=NEWBIRTH;h.descriptors=[(NEWPID,"12","w",path)]
                await h.sessions.refresh()
            else:
                await h.open();await _first_bind(h,store,state)
            _append_turn(path,"two")
            if case=="dead_pid":
                async def record(pid):return None
                monkeypatch.setattr(module,"process_record",record)
            if case=="wrong_command":h.command="/somewhere/other-codex"
            if case=="wrong_uid":
                async def record(pid):return {"pid":int(pid),"uid":os.getuid()+9999,
                    "start_id":h.birth,"command":h.command}
                monkeypatch.setattr(module,"process_record",record)
            if case=="ambiguous":
                other=path.with_name("b.jsonl");write_log(other,"native-b")
                h.descriptors=[(NEWPID,"12","w",path),(NEWPID,"13","w",other)]
            if case=="foreign_inode":
                other=path.with_name("foreign.jsonl");write_log(other,"native-foreign","xturn")
                h.descriptors=[(NEWPID,"12","w",other)]
            if case=="foreign_session":
                # SAME inode as the bound transcript, but the rollout's session
                # identity has changed — the last-line-of-defense session_id check
                # must refuse (inode reuse cannot cross-bind another session).
                write_log(path,"native-b","foreign")
            if case=="tmux_mismatch":
                async def pane(name):return "5555"
                h.pane_pid=pane
            if case=="cas_lost":
                # The compare-and-swap lost to a concurrent binding change (or the
                # durable row's pane_pid still lags the registry): rebind must
                # leave the row untouched and refuse this pass.
                async def norebind(*a,**k):return None
                monkeypatch.setattr(store,"rebind_observer_pane",norebind)
            assert await h.run(h.ingest(),_StreamIngest())==0
            binding=(await store.fetch_session("h","v2-root")).get("observer_binding") or {}
            # No rebind occurred: the stale spawn PID is untouched.
            if case!="no_transcript":
                assert binding.get("pane_pid")==PID and binding.get("pane_started_at")==BIRTH
            tail=await store.fetch_session_event_tail("h:v2-root",limit=500)
            assert all(e.get("session_id") not in ("native-b","native-foreign") for e in tail)
            assert all("Operator goal two" not in json.dumps(e) for e in tail),"gap not ingested under an unproven pane"
        finally:_close_stream(state);store.stop()
    asyncio.run(run())


def test_claude_root_binding_preserves_history_without_new_engagement(tmp_path,monkeypatch):
    async def run():
        store=Store(":memory:");store.start();state=_StreamIngest()
        try:
            path=tmp_path/".claude"/"projects"/"a.jsonl";path.parent.mkdir(parents=True)
            def event(turn,stamp):
                return json.dumps({"type":"user","sessionId":"native-a","uuid":turn,"timestamp":stamp,
                    "message":{"role":"user","content":"Operator goal "+turn}})+"\n"
            path.write_text(event("history","2026-09-08T16:20:00Z"))
            h=Harness(store,monkeypatch,path,provider="claude");await h.open();ingest=h.ingest()
            assert await h.run(ingest,state)==1
            assert h.sessions.get("h:v2-root").get("operator_activity_at") is None
            assert (await store.fetch_session("h","v2-root"))["observer_binding"]["transcript"]["session_id"]=="native-a"
            with path.open("a") as log:log.write(event("fresh","2026-09-09T16:20:00Z"))
            assert await h.run(ingest,state)==1
            assert h.sessions.get("h:v2-root")["operator_activity_at"] is not None
            assert len(await store.fetch_session_event_tail("h:v2-root",limit=500))==2
        finally:_close_stream(state);store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("case, observed, expected", [
    ("clock_shift", ["boot-a", 501], 1),
    ("changed_ticks", ["boot-a", 502], 0),
    ("changed_boot", ["boot-b", 501], 0),
    ("observation_unavailable", None, 0),
    ("legacy_shift", ["boot-a", 501], 0),
])
def test_first_bind_uses_stable_birth_not_printed_time(tmp_path, monkeypatch, case, observed, expected):
    from spawnctl import SpawnCtl
    from types import SimpleNamespace

    async def run():
        store = Store(":memory:"); store.start(); state = _StreamIngest()
        try:
            path = tmp_path / ".codex" / "sessions" / "a.jsonl"
            write_log(path)
            h = Harness(store, monkeypatch, path)
            record = module.process_record
            async def captured(pid):
                return {**await record(pid), **({"birth": ["boot-a", 501]} if case != "legacy_shift" else {})}
            monkeypatch.setattr("prockill.process_record", captured)
            assert await store.reserve_stream_id("h", "v2-root", ttl_s=60, request_id="spawn", nonce="nonce")
            assert await store.record_spawn_intent("h", "v2-root", {"open_fields": {"session_generation": "gen-a"}},
                                                   request_id="spawn", nonce="nonce")
            ctl = SimpleNamespace(sessions=h.sessions, hosts=None, store=store)
            ctl._pane_started_at = lambda *args, **kwargs: SpawnCtl._pane_started_at(ctl, *args, **kwargs)
            assert await SpawnCtl._commit_pane_bound(ctl, "h", "v2-root", "spawn", h, nonce="nonce")
            await h.sessions.open("h", "v2-root", fence="spawn", provider="codex", pane_pid=PID,
                                  created_at="2026-09-09T16:19:32Z", session_generation="gen-a",
                                  observer_binding={"executable": EXE})
            durable = await store.fetch_session("h", "v2-root")
            stored_birth = durable["observer_binding"].get("birth")
            h.birth = "Wed Sep 9 11:00:10 2026" if case in {"clock_shift", "legacy_shift"} else BIRTH
            async def after(pid):
                return {**await record(pid), **({"birth": observed} if observed is not None else {})}
            monkeypatch.setattr(module, "process_record", after)
            assert await h.run(h.ingest(), state) == expected
            assert len(await store.fetch_session_event_tail("h:v2-root", limit=500)) == expected
            assert stored_birth == (None if case == "legacy_shift" else ["boot-a", 501])
            if expected:
                assert await h.run(h.ingest(), state) == 0
        finally:
            _close_stream(state); store.stop()
    asyncio.run(run())


def test_anchored_claude_cannot_rebind_reused_pid_with_new_birth(tmp_path, monkeypatch):
    async def run():
        store = Store(":memory:"); store.start()
        try:
            path = tmp_path / "claude.jsonl"
            path.write_text(json.dumps({"type": "user", "sessionId": "native-a", "uuid": "one",
                                       "message": {"role": "user", "content": "hello"}}) + "\n")
            h = Harness(store, monkeypatch, path, provider="claude")
            await h.open()
            anchored = {**h.sessions.get("h:v2-root")["observer_binding"], "birth": ["boot-a", 501],
                        "transcript": {"path": str(path), "session_id": "native-a", "provider": "claude",
                                       "file_id": [path.stat().st_dev, path.stat().st_ino]}}
            await store.update_session("h", "v2-root", observer_binding=anchored,
                                       jsonl_path=str(path), claude_session_id="native-a")
            await h.sessions.refresh()
            h.birth = "Wed Sep 9 11:00:10 2026"
            original = module.process_record
            async def after(pid):
                return {**await original(pid), "birth": ["boot-a", 502]}
            monkeypatch.setattr(module, "process_record", after)
            row = h.sessions.get("h:v2-root")
            assert await h.ingest()._maybe_rebind_observer_pane(row, "v2-root") == row
            assert (await store.fetch_session("h", "v2-root"))["observer_binding"] == anchored
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize("ending", [501, 502, None], ids=["stable", "changed", "unavailable"])
def test_process_record_brackets_ps_with_linux_birth_observations(monkeypatch, ending):
    import prockill

    values = iter([["boot-a", 501], ["boot-a", ending] if ending is not None else None])
    monkeypatch.setattr(prockill.sys, "platform", "linux")
    monkeypatch.setattr(prockill, "_linux_birth", lambda pid: next(values))

    class FakePS:
        returncode = 0

        async def communicate(self):
            return f"{PID} {os.getuid()} {BIRTH} {EXE}".encode(), b""

    async def fake_ps(*args, **kwargs):
        assert args[0] == "ps"
        return FakePS()

    monkeypatch.setattr(prockill.asyncio, "create_subprocess_exec", fake_ps)
    record = asyncio.run(prockill.process_record(PID))
    if ending == 501:
        assert record["birth"] == ["boot-a", 501]
        assert record["start_id"] == BIRTH
    else:
        assert record is None
