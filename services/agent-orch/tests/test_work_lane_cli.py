"""`agent-orch work-lane` wire shapes (spec D7 CLI)."""

from __future__ import annotations

import json

import pytest

from agent_orch import cli, work_lane_cli


@pytest.fixture(autouse=True)
def _composite_stream_id(monkeypatch):
    monkeypatch.setattr(work_lane_cli, "DEFAULT_COMPOSITE", "home:assistant")


def _wire(monkeypatch, reply):
    sent = []

    async def fake_once(_config, payload, *, timeout):
        sent.append(payload)
        return reply(payload) if callable(reply) else reply

    monkeypatch.setattr(cli, "assistant_once", fake_once)
    monkeypatch.setattr(cli, "prompt_ask_once", fake_once)
    monkeypatch.setattr(cli, "load_config", lambda: object())
    return sent


def _run(argv):
    args = cli.build_parser().parse_args(argv)
    return args.func(args)


def test_accountable_thread_operations_and_readback(monkeypatch, tmp_path, capsys):
    thread = "thr-" + "1" * 32
    sent = _wire(monkeypatch, {"type": "assistant.operation.ok"})
    fence = ["--expected-version", "3", "--request-id", "explicit"]
    assert _run(["work-lane", "bind-thread", "wl-1", thread, *fence]) == 0
    assert sent[-1]["operation"] == "work_lane.bind_thread"
    assert sent[-1]["expected_lane_version"] == 3
    assert sent[-1]["payload"] == {"accountable_thread_id": thread}
    assert _run(["work-lane", "set-state", "wl-1", *fence, "--to", "paused", "--parked",
                 "--reason", "Reopen", "--accountable-thread-id", thread]) == 0
    assert sent[-1]["payload"]["accountable_thread_id"] == thread
    apply = tmp_path / "promote.json"
    apply.write_text(json.dumps([{"adoption_key": "request:fixture", "lane_id": "wl-1",
                                 "accountable_thread_id": thread, "expected_lane_version": 3}]))
    assert _run(["work-lane", "adopt", "--apply", str(apply)]) == 0
    assert sent[-1]["expected_lane_version"] == 3
    assert sent[-1]["payload"]["accountable_thread_id"] == thread
    assert "expected_lane_version" not in sent[-1]["payload"]
    capsys.readouterr()
    lane = {"lane_id": "wl-1", "version": 3, "accountable_thread_id": thread, "executor": None}
    _wire(monkeypatch, {"type": "work_lanes.show.ok", "lane": lane, "projection": lane})
    assert _run(["work-lane", "show", "wl-1"]) == 0
    assert f"accountable thread {thread}  executor Vacant" in capsys.readouterr().out


def test_work_defer_routes_set_and_clear(monkeypatch):
    sent = _wire(monkeypatch, {"type": "work.defer.ok"})
    assert _run(["work", "defer", "spec_demo__bridge", "--until", "2026-12-09T12:00:00Z",
                 "--reason", "Waiting for a supplier."]) == 0
    assert _run(["work", "defer", "spec_demo__bridge", "--clear"]) == 0
    assert sent == [
        {"type": "work.defer", "spec_id": "spec_demo__bridge", "until": "2026-12-09T12:00:00Z",
         "reason": "Waiting for a supplier."},
        {"type": "work.defer", "spec_id": "spec_demo__bridge", "clear": True},
    ]


def test_list_and_show_are_read_verbs(monkeypatch, capsys):
    lane = {"lane_id": "wl-1", "version": 2, "state": "paused", "state_reason": "lead_lost",
            "owner_kind": "fd", "title": "T", "lead": None,
            "visible_chat": {"stream_id": "home:assistant", "available": "open"}}
    sent = _wire(monkeypatch, {"type": "work_lanes.list.ok", "lanes": [lane]})
    assert _run(["work-lane", "list", "--include-done"]) == 0
    assert sent[-1] == {"type": "work_lanes.list", "include_done": True, "limit": 200}
    assert "[Paused]" in capsys.readouterr().out
    sent = _wire(monkeypatch, {"type": "work_lanes.show.ok", "lane": {"lane_id": "wl-1"}, "projection": lane,
                               "events": [], "updates": []})
    assert _run(["work-lane", "show", "wl-1", "--json"]) == 0
    assert sent[-1] == {"type": "work_lanes.show", "lane_id": "wl-1"}


def test_show_prints_structured_details_without_members_flag(monkeypatch, capsys):
    member = {"spec_id": "spec_demo__detail", "status": "in_progress", "status_line": "Tests pass.",
              "status_text": "Tests pass. Awaiting F12 review.", "blockers_text": "Waiting for the release window.",
              "progress_text": "Retired field.",
              "next_action_text": "Review the result.",
              "next_line": "Review the result.", "worked": {"active_h": 0.5},
              "lead_seat": {"stream_id": "host-a:lead"},
              "criteria": [{"title": "Check `code`", "disposition": "open"}],
              "transitions": [{"status": "in_progress", "at": "2026-01-01"}]}
    _wire(monkeypatch, {"type": "work_lanes.show.ok", "lane": {"lane_id": "wl-1"},
                        "projection": {"lane_id": "wl-1", "icon": "phone"}, "members": [member]})
    assert _run(["work-lane", "show", "wl-1"]) == 0
    output = capsys.readouterr().out
    assert "icon: phone" in output
    for key in ("worked", "lead_seat", "criteria", "transitions", "Status", "Next action", "Blockers"):
        assert f"{key}:" in output
    assert "Check `code`" in output and "Tests pass." in output
    assert "F12 review" in output and "Waiting for the release window." in output
    assert "Progress:" not in output and "Retired field." not in output


def test_show_prints_lane_progress_keys(monkeypatch, capsys):
    entry = {"at": "2026-11-10T10:00:00Z", "spec_id": "spec_demo__detail", "kind": "checks", "count": 1}
    member = {"spec_id": "spec_demo__detail", "status": "in_progress", "progress_at": "2026-11-10T10:00:00Z",
              "summary_line": "Readable summary.", "estimate_first": {"p25": 1, "p75": 3, "median": 2},
              "unblocks": [{"spec_id": "spec_demo__waiting", "title": "Waiting item"}], "recent": [entry]}
    projection = {"lane_id": "wl-1", "goal_classes": "wq-", "goal_counts": [1, 0, 1, 0],
                  "progress_at": "2026-11-10T10:00:00Z", "state_at": "2026-11-09T08:00:00Z",
                  "goals": [{"goal_id": "g_" + "a" * 24, "left_h": 3.5, "moving": 1}],
                  "default_goal": {"state": "in_progress", "left_h": None}, "recent": [entry]}
    _wire(monkeypatch, {"type": "work_lanes.show.ok", "lane": {"lane_id": "wl-1"},
                        "projection": projection, "members": [member]})
    assert _run(["work-lane", "show", "wl-1"]) == 0
    output = capsys.readouterr().out
    for key in ("goal_classes", "goal_counts", "progress_at", "state_at", "goals", "default_goal", "recent",
                "summary_line", "estimate_first", "unblocks"):
        assert f"{key}:" in output, key
    assert "Waiting item" in output and '"left_h": 3.5' in output and "2026-11-09T08:00:00Z" in output


def test_detail_rendering_follows_released_policy_declarations(monkeypatch, capsys):
    from _shared import checkpoint_policy as policy
    from agent_orch.work_lane_cli import _print_members
    field = policy.Field("review", "Review note", "review_text", "Review evidence.")
    monkeypatch.setattr(policy, "FIELDS", (*policy.FIELDS, field))
    _print_members([{"spec_id": "spec_demo__visible", "review_text": "F12 reproduced."}])
    assert "Review note: F12 reproduced." in capsys.readouterr().out


def test_mutators_wrap_assistant_operation(monkeypatch):
    sent = _wire(monkeypatch, {"type": "assistant.operation.ok"})
    assert _run(["work-lane", "set-state", "wl-1", "--to", "done", "--outcome", "Shipped",
                 "--reason", "Verified delivery", "--expected-version", "3", "--request-id", "r1", "--confirmation-question-id", "q1"]) == 0
    assert sent[-1] == {
        "type": "assistant.operation", "request_id": "r1", "composite_stream_id": "home:assistant",
        "dispatch_id": "none", "operation": "work_lane.set_state", "lane_id": "wl-1",
        "expected_lane_version": 3,
        "payload": {"to": "done", "outcome": "Shipped", "reason": "Verified delivery"}}
    assert _run(["work-lane", "update", "wl-1", "--kind", "milestone", "--source-id", "m1", "--summary", "S",
                 "--grouped-source-ids", "a,b", "--expected-version", "4", "--request-id", "r2"]) == 0
    assert sent[-1]["payload"] == {"kind": "milestone", "source_id": "m1", "summary": "S",
                                   "grouped_source_ids": ["a", "b"]}
    assert _run(["work-lane", "set-lead", "wl-1", "--lead-stream-id", "h:s", "--lead-generation", "g",
                 "--expected-version", "5", "--request-id", "r3"]) == 0
    assert sent[-1]["payload"] == {"lead": {"stream_id": "h:s", "generation": "g"}}
    assert _run(["work-lane", "set-lead", "wl-1", "--expected-version", "5", "--request-id", "r4"]) == 2
    with pytest.raises(SystemExit):
        _run(["work-lane", "set-state", "wl-1", "--to", "done", "--request-id", "r5"])  # version required


def test_adopt_apply_uses_stable_request_ids(monkeypatch, tmp_path, capsys):
    sent = _wire(monkeypatch, {"type": "assistant.operation.ok"})
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"candidates": [
        {"adoption_key": "stream:h:a", "title": "A", "owner_kind": "operator", "work_state": "paused",
         "visible_chat": {"stream_id": "h:a", "generation": "g"}, "evidence": {"role": "lead"}},
    ]}))
    assert _run(["work-lane", "adopt", "--apply", str(plan)]) == 0
    assert _run(["work-lane", "adopt", "--apply", str(plan)]) == 0
    assert [m["request_id"] for m in sent] == ["adopt:stream:h:a", "adopt:stream:h:a"]
    assert "evidence" not in sent[0]["payload"] and sent[0]["operation"] == "work_lane.adopt"
    assert _run(["work-lane", "adopt", "--preview"]) == 0
    assert sent[-1] == {"type": "work_lanes.adopt_preview", "composite_stream_id": "home:assistant"}
    assert _run(["work-lane", "adopt"]) == 2


@pytest.mark.parametrize("command", ["request-confirmation", "set-owner"])
def test_retired_lane_commands_are_unavailable(command):
    with pytest.raises(SystemExit) as refusal:
        _run(["work-lane", command, "wl-1"])
    assert refusal.value.code == 2


def test_member_commands_and_preview_payload(monkeypatch, tmp_path):
    sent = _wire(monkeypatch, {"type": "assistant.operation.ok"})
    assert _run(["work-lane", "set-members", "wl-1", "--member", "spec_demo__one", "--member", "spec_demo__two",
                 "--expected-version", "3", "--request-id", "members-1"]) == 0
    assert sent[-1]["operation"] == "work_lane.set_members"
    assert sent[-1]["payload"] == {"members": ["spec_demo__one", "spec_demo__two"], "no_spec_reason": None}
    assert _run(["work-lane", "show", "wl-1", "--members", "--json"]) == 0
    assert sent[-1]["members"] is True
    assert _run(["work-lane", "adopt", "--preview", "--epic", "epic_demo"]) == 0
    assert sent[-1]["epic"] == "epic_demo"
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps([{"adoption_key": "stream:h:b", "members": ["spec_demo__one"],
                                 "no_spec_reason": None, "evidence": "preview only"}]))
    assert _run(["work-lane", "adopt", "--apply", str(plan)]) == 0
    assert sent[-1]["payload"]["members"] == ["spec_demo__one"]
    assert "evidence" not in sent[-1]["payload"]


@pytest.mark.parametrize("completion,reported,stale", [(True, False, False), (None, None, True), (False, True, False)])
def test_r6_json_passthrough_and_unchanged_human_text(monkeypatch, capsys, completion, reported, stale):
    lane = {"lane_id": "wl-1", "version": 2, "state": "paused", "state_reason": "lead_lost",
            "owner_kind": "fd", "title": "T", "lead": None,
            "visible_chat": {"stream_id": "fixture:chat", "available": "open"}}
    _wire(monkeypatch, {"type": "work_lanes.list.ok", "lanes": [lane]})
    _run(["work-lane", "list"])
    prior = capsys.readouterr().out
    enriched = dict(lane, completion_pending=completion, lead_reported_done=reported, stale=stale)
    reply = {"type": "work_lanes.list.ok", "lanes": [enriched]}
    _wire(monkeypatch, reply)
    _run(["work-lane", "list"])
    assert capsys.readouterr().out == prior
    _run(["work-lane", "list", "--json"])
    assert json.loads(capsys.readouterr().out) == reply
    reply = {"type": "work_lanes.show.ok", "lane": {"lane_id": "wl-1"}, "projection": enriched,
             "events": [], "updates": []}
    _wire(monkeypatch, reply)
    _run(["work-lane", "show", "wl-1", "--members", "--json"])
    assert json.loads(capsys.readouterr().out) == reply


def test_preview_conflicts_retained_and_display_metadata_stripped(monkeypatch, tmp_path, capsys):
    conflicts = [{"spec_id": "spec_demo__bridge", "lane_id": "wl-existing"}]
    candidate = {"adoption_key": "request:preview", "members": ["spec_demo__bridge"], "member_conflicts": conflicts,
                 "member_sources": [{"epic_id": "epic_demo"}], "evidence": {"role": "lead"}}
    _wire(monkeypatch, {"type": "work_lanes.adopt_preview.ok", "candidates": [candidate]})
    assert _run(["work-lane", "adopt", "--preview"]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"][0]["member_conflicts"] == conflicts
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps([candidate]))
    sent = _wire(monkeypatch, {"type": "assistant.operation.ok"})
    assert _run(["work-lane", "adopt", "--apply", str(plan)]) == 0
    assert sent[0]["payload"] == {"adoption_key": "request:preview", "members": ["spec_demo__bridge"]}


def test_offline_dispatch_forbids_config_store_socket_watcher_and_writes(tmp_path, monkeypatch, capsys):
    import builtins
    import hashlib
    import io
    import os
    import socket
    import sqlite3
    from _shared.specs_service import SpecsSubsystem
    from agent_orch import config, work_lane_cli
    root = tmp_path / "root"
    folder = root / "work" / "in_progress" / "demo__bridge"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text("---\nid: spec_demo__bridge\n---\n## Estimate\n- remaining_work_h: 2–4 (median 3) as_of 2026-10-09\n")
    (folder / "summary.md").write_text("Synthetic summary\n")
    before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    source = __import__('pathlib').Path(work_lane_cli.__file__)
    source_before = source.read_bytes()
    value = {"schema": "work_lane_estimate_manifest_v1", "lanes": [{"composite_stream_id": "example:assistant",
        "lane_id": "wl-test", "state": "paused", "members_total": 1, "members": ["spec_demo__bridge"]}]}
    def forbidden(*args, **kwargs):
        raise AssertionError("offline path attempted configuration, database, socket or watcher I/O")
    monkeypatch.setattr(cli, "load_config", forbidden)
    monkeypatch.setattr(config, "load_config", forbidden)
    monkeypatch.setattr(work_lane_cli, "_call", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(SpecsSubsystem, "start", forbidden)
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path / "trap-environment-root"))
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps(value)))
    real_open, real_os_open = io.open, os.open
    def readonly(file, mode="r", *args, **kwargs):
        assert not any(c in mode for c in "wax+")
        return real_open(file, mode, *args, **kwargs)
    def readonly_fd(file, flags, *args, **kwargs):
        assert not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        return real_os_open(file, flags, *args, **kwargs)
    with monkeypatch.context() as guards:
        guards.setattr(io, "open", readonly)
        guards.setattr(builtins, "open", readonly)
        guards.setattr(os, "open", readonly_fd)
        assert cli.main(["work-lane", "estimate-preview", "--memory-root", str(root), "--lanes-json", "-"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["errors"] == [] and result["lanes"][0]["open_estimate_h"] == {"p25": 2, "p75": 4, "median": 3}
    assert {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    assert source.read_bytes() == source_before


@pytest.mark.parametrize("args", [[], ["--lanes-json", "-"], ["--memory-root", "/synthetic"],
                                  ["--memory-root", "/synthetic", "--lanes-json", "manifest.json"]])
def test_offline_requires_explicit_root_and_literal_stdin(args):
    with pytest.raises(SystemExit) as result:
        _run(["work-lane", "estimate-preview", *args])
    assert result.value.code == 2


def test_legacy_active_reason_has_no_lead_lost_banner(monkeypatch, capsys):
    lane = {"lane_id": "wl-9", "version": 3, "state": "active", "state_reason": "lead_lost",
            "owner_kind": "fd", "title": "T", "lead": {"stream_id": "h:dead", "qualifies": False},
            "visible_chat": {"stream_id": "h:composite", "available": "open"}}
    _wire(monkeypatch, {"type": "work_lanes.list.ok", "lanes": [lane]})
    assert _run(["work-lane", "list"]) == 0
    out = capsys.readouterr().out
    assert "[In progress]" in out and "LEAD LOST" not in out and "lead_lost" not in out


@pytest.mark.parametrize("state,parked,lane_word", [
    ("active", None, "In progress"),
    ("paused", None, "Paused"),
    ("blocked", None, "Blocked"),
    ("paused", {"at": "2026-01-01T00:00:00Z", "reason": "Later"}, "Parked"),
    ("done", None, "Done"),
])
@pytest.mark.parametrize("led", [False, True])
@pytest.mark.parametrize("transition", ["2026-11-10T12:00:00Z", "2026-11-08T12:00:00Z"])
def test_lane_and_member_words_in_list_and_detail(monkeypatch, capsys, state, parked, lane_word, led, transition):
    stages = {"backlog": "Backlog", "ready_for_dev": "Ready for dev", "analysis": "Analysis",
              "in_progress": "Ready", "needs_qa": "Needs QA", "blocked": "Blocked",
              "completed": "Done", "deprecated": "Deprecated"}
    members = [{"spec_id": f"spec_example__{status}", "status": status,
                "transitions": [{"status": status, "at": transition}],
                "lead_seat": {"stream_id": "sample:lead"} if led else None}
               for status in stages]
    lane = {"lane_id": "wl-1", "state": state, "parked": parked, "members": members,
            "state_reason": "lead_lost", "lead": {"stream_id": "sample:lead", "qualifies": False,
                                                  "presence": {"online": True}}}
    stored = {"lane_id": "wl-1", "work_state": state, "work_state_reason": "lead_lost",
              "parked_at": parked["at"] if parked else None, "parked_reason": parked["reason"] if parked else None}
    _wire(monkeypatch, lambda request: (
        {"type": "work_lanes.list.ok", "lanes": [lane] if state != "done" or request["include_done"] else []}
        if request["type"] == "work_lanes.list"
        else {"type": "work_lanes.show.ok", "lane": stored, "projection": lane, "members": members}
    ))
    for command in (["list", "--include-done", "--members"], ["show", "wl-1"]):
        assert _run(["work-lane", *command]) == 0
        output = capsys.readouterr().out
        assert f"[{lane_word}" in output
        if command[0] == "show":
            assert f"stored {lane_word}  owner_kind=" in output
        assert "not qualifying" not in output and "lead_lost" not in output and "lead lost" not in output.lower()
        for status, label in stages.items():
            expected = "In progress" if led else label
            assert f"spec_example__{status}  {expected}  AC" in output
    assert _run(["work-lane", "list"]) == 0
    assert ("wl-1" in capsys.readouterr().out) == (state != "done")
    assert _run(["work-lane", "show", "wl-1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["lane"] == stored


def test_unattended_is_read_only_and_reports_quality(monkeypatch, capsys):
    work = {"label": "in_progress with no assigned implementation lead", "count": 1,
            "quality": "partial", "omitted_count": 2, "error": None,
            "items": [{"spec_id": "spec_demo__one", "repo": "demo", "age_s": None}]}
    sent = _wire(monkeypatch, {"type": "work.unattended.ok", "unattended_work": work})
    assert _run(["work", "unattended", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["unattended_work"] == work
    assert sent == [{"type": "work.unattended"}]
    assert _run(["work", "unattended"]) == 0
    text = capsys.readouterr().out
    assert "partial" in text and "omitted 2" in text and "age unknown" in text
    work.update(quality="unavailable", count=0, error="work_index_unavailable", items=[])
    assert _run(["work", "unattended"]) == 0
    assert "unavailable" in capsys.readouterr().out


@pytest.mark.parametrize("conflicts", [0, 1, 2])
def test_add_member_preserves_concurrent_members_and_bounds_retry(monkeypatch, capsys, conflicts):
    version, members, attempts = 3, ["spec_demo__first"], 0
    def reply(payload):
        nonlocal version, members, attempts
        if payload["type"] == "work_lanes.show":
            assert "members_after" not in payload
            return {"type": "work_lanes.show.ok", "lane": {"version": version},
                    "members_total": 40, "members_next": "next-page"}
        attempts += 1
        assert payload["operation"] == "work_lane.set_members"
        assert payload["expected_lane_version"] == version
        if attempts <= conflicts:
            version += 1
            members.append(f"spec_demo__concurrent_{attempts}")
            return {"type": "assistant.operation.error", "error_code": "assistant_lane_version_conflict"}
        assert payload["payload"] == {"append_member": "spec_demo__new"}
        version += 1
        members.append("spec_demo__new")
        return {"type": "assistant.operation.ok", "lane": {"version": version, "members": members}}
    sent = _wire(monkeypatch, reply)
    assert _run(["work-lane", "add-member", "wl-1", "spec_demo__new"]) == (1 if conflicts == 2 else 0)
    assert attempts == min(conflicts + 1, 2)
    writes = [m for m in sent if m["type"] == "assistant.operation"]
    assert all(m["request_id"] for m in writes)
    if len(writes) == 2:
        assert writes[0]["request_id"] != writes[1]["request_id"]
    assert json.loads(capsys.readouterr().out)["type"] == ("assistant.operation.error" if conflicts == 2 else "assistant.operation.ok")


@pytest.mark.parametrize("error", ["work_lane_members_unchanged", "work_lane_member_unresolved", "work_lane_actor_unverified"])
def test_add_member_preserves_other_refusals_without_retry(monkeypatch, capsys, error):
    def reply(payload):
        if payload["type"] == "work_lanes.show":
            return {"type": "work_lanes.show.ok", "lane": {"version": 7, "members": ["spec_demo__first"]}}
        return {"type": "assistant.operation.error", "error_code": error}
    sent = _wire(monkeypatch, reply)
    assert _run(["work-lane", "add-member", "wl-1", "spec_demo__new", "--request-id", "caller-id"]) == 1
    assert len(sent) == 2 and sent[-1]["request_id"] == "caller-id"
    assert json.loads(capsys.readouterr().out)["error_code"] == error


def test_add_member_repeat_uses_unique_members_and_stable_request(monkeypatch, capsys):
    def reply(payload):
        if payload["type"] == "work_lanes.show":
            return {"type": "work_lanes.show.ok", "lane": {"version": 8, "members": ["spec_demo__new"]}}
        return {"type": "assistant.operation.error", "error_code": "work_lane_members_unchanged"}
    sent = _wire(monkeypatch, reply)
    for _ in range(2):
        assert _run(["work-lane", "add-member", "wl-1", "spec_demo__new"]) == 1
        assert json.loads(capsys.readouterr().out)["error_code"] == "work_lane_members_unchanged"
    writes = [msg for msg in sent if msg["type"] == "assistant.operation"]
    assert [msg["payload"] for msg in writes] == [{"append_member": "spec_demo__new"}] * 2
    assert writes[0]["request_id"] == writes[1]["request_id"]


def test_add_member_show_failure_never_writes(monkeypatch):
    sent = _wire(monkeypatch, {"type": "work_lanes.show.error", "error_code": "work_lane_not_found"})
    assert _run(["work-lane", "add-member", "wl-1", "spec_demo__new"]) == 1
    assert len(sent) == 1


def test_add_member_explicit_request_id_survives_conflict(monkeypatch):
    reads = 0
    def reply(payload):
        nonlocal reads
        if payload["type"] == "work_lanes.show":
            reads += 1
            return {"type": "work_lanes.show.ok", "lane": {"version": reads, "members": []}}
        assert payload["request_id"] == "caller-id"
        if reads == 1:
            return {"type": "assistant.operation.error", "error_code": "assistant_lane_version_conflict"}
        return {"type": "assistant.operation.ok"}
    sent = _wire(monkeypatch, reply)
    assert _run(["work-lane", "add-member", "wl-1", "spec_demo__new", "--request-id", "caller-id"]) == 0
    assert len(sent) == 4


def test_parked_flag_and_usage_rejection(monkeypatch):
    sent = _wire(monkeypatch, {"type": "assistant.operation.ok"})
    base = ["work-lane", "set-state", "wl-1", "--parked", "--reason", "Later", "--expected-version", "3", "--request-id", "park"]
    assert _run(base + ["--to", "paused"]) == 0
    assert sent[-1]["payload"] == {"to": "paused", "parked": True, "reason": "Later"}
    for target in ("active", "blocked", "done"):
        assert _run(base + ["--to", target]) == 2
    assert len(sent) == 1


def test_parked_printed_in_list_and_show(monkeypatch, capsys):
    lane = {"lane_id": "wl-1", "state": "paused", "parked": {"at": "2026-01-01T00:00:00Z", "reason": "Later"}}
    _wire(monkeypatch, {"type": "work_lanes.list.ok", "lanes": [lane]})
    assert _run(["work-lane", "list"]) == 0
    assert "Parked since 2026-01-01T00:00:00Z: Later" in capsys.readouterr().out
    _wire(monkeypatch, {"type": "work_lanes.show.ok", "projection": lane, "lane": lane})
    assert _run(["work-lane", "show", "wl-1"]) == 0
    assert "Parked since 2026-01-01T00:00:00Z: Later" in capsys.readouterr().out


@pytest.mark.parametrize('flags,payload', [
    (['--icon', 'briefcase'], {'icon': 'briefcase'}),
    (['--icon', 'film', '--title', 'Studio'], {'icon': 'film', 'title': 'Studio'}),
    (['--summary', 'New summary'], {'summary': 'New summary'}),
])
def test_set_text_icon_flags(monkeypatch, flags, payload):
    sent = _wire(monkeypatch, {'type': 'assistant.operation.ok'})
    assert _run(['work-lane', 'set-text', 'wl-1', '--expected-version', '3', '--request-id', 'icon', *flags]) == 0
    assert sent[-1]['payload'] == payload
    assert sent[-1]['expected_lane_version'] == 3 and sent[-1]['request_id'] == 'icon'


def test_set_text_icon_usage_and_daemon_refusal(monkeypatch, capsys):
    sentence = ('"calender" is not a lane symbol. Choose one for "Trips". Close matches: calendar, plane. '
                'See all with: agent-orch work-lane icons')
    refusal = {'type': 'assistant.operation.error', 'error_code': 'work_lane_icon_invalid', 'error': sentence,
               'suggestions': ['calendar', 'plane']}
    sent = _wire(monkeypatch, refusal)
    base = ['work-lane', 'set-text', 'wl-1', '--expected-version', '3', '--request-id', 'icon']
    assert _run(base) == 2
    with pytest.raises(SystemExit) as error:
        _run(base + ['--clear-icon'])
    assert error.value.code == 2 and sent == []
    capsys.readouterr()
    assert _run(base + ['--icon', 'calender']) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out) == refusal and printed.err == sentence + '\n'
    # A bare code has no sentence, so nothing is added on stderr.
    _wire(monkeypatch, {'type': 'assistant.operation.error', 'error_code': 'work_lane_not_found', 'error': 'work_lane_not_found'})
    assert _run(base + ['--icon', 'film']) == 1 and capsys.readouterr().err == ''


def test_adopt_apply_sends_the_symbol_and_prints_a_refusal_sentence(monkeypatch, tmp_path, capsys):
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps([{'adoption_key': 'stream:one', 'title': 'Trips', 'icon': 'plane', 'suggested_icon': 'map'},
                                {'adoption_key': 'stream:two', 'title': 'Trips', 'suggested_icon': 'plane'}]))
    sentence = 'Choose a symbol for "Trips". Close matches: plane. See all with: agent-orch work-lane icons'
    def reply(message):
        if 'icon' in message['payload']:
            return {'type': 'assistant.operation.ok'}
        return {'type': 'assistant.operation.error', 'error_code': 'work_lane_icon_required', 'error': sentence,
                'suggestions': ['plane']}
    sent = _wire(monkeypatch, reply)
    assert _run(['work-lane', 'adopt', '--apply', str(plan)]) == 1
    assert [message['payload'] for message in sent] == [
        {'adoption_key': 'stream:one', 'title': 'Trips', 'icon': 'plane'}, {'adoption_key': 'stream:two', 'title': 'Trips'}]
    assert capsys.readouterr().err == sentence + '\n'


def test_an_older_refusal_keeps_its_sentence_off_stderr(monkeypatch, tmp_path, capsys):
    refusal = {'type': 'assistant.operation.error', 'error_code': 'unauthorized', 'error': 'Only the bound desk may do this'}
    _wire(monkeypatch, refusal)
    assert _run(['work-lane', 'set-text', 'wl-1', '--expected-version', '3', '--request-id', 'icon', '--icon', 'film']) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out) == refusal and printed.err == ''
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps([{'adoption_key': 'stream:one', 'title': 'Trips', 'icon': 'plane'}]))
    assert _run(['work-lane', 'adopt', '--apply', str(plan)]) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out)['response'] == refusal and printed.err == ''


def test_icons_lists_the_table_without_a_daemon(monkeypatch, capsys):
    sent = _wire(monkeypatch, {'type': 'unexpected'})
    assert _run(['work-lane', 'icons']) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == 'Work' and sum(line.startswith('  ') for line in lines) == 104
    assert '  coins       Coins: money, finance, budget, savings, payment, cash, income' in lines
    assert lines.index('Money and law') < lines.index('Tech')
    assert _run(['work-lane', 'icons', '--match', 'household budget']) == 0
    assert [line.split()[0] for line in capsys.readouterr().out.splitlines() if line.startswith('  ')] == ['coins', 'home']
    assert _run(['work-lane', 'icons', '--match', 'household budget', '--json']) == 0
    assert [icon['key'] for icon in json.loads(capsys.readouterr().out)['icons']] == ['home', 'coins']
    assert _run(['work-lane', 'icons', '--json']) == 0
    listed = json.loads(capsys.readouterr().out)['icons']
    assert len(listed) == 104 and set(listed[0]) == {'key', 'label', 'group', 'keywords'}
    assert _run(['work-lane', 'icons', '--match', 'zzz']) == 0
    assert capsys.readouterr().out.startswith('No symbol matches.')
    assert sent == []


def test_lane_line_shows_project_id():
    line = work_lane_cli._lane_line({'lane_id': 'wl-one', 'version': 1, 'state': 'paused',
                                     'title': 'Lane', 'project_id': 'wp-one'})
    assert 'project wp-one' in line
