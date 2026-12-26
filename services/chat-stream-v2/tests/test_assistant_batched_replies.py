"""Batched replies over a real daemon socket and the command line."""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import time

import pytest

from smoke.test_assistant_owed_socket import eventually, operator_send

SERVICE = Path(__file__).resolve().parents[1]
CLI = SERVICE.parent / "agent-orch"
COMPOSITE = "fixture-host:assistant"
SEAT = "fixture-host:v2-test"
GOAL = "goal:epic_example"


@contextmanager
def daemon(root, *, owes_required=True, ledger_fail=False, extra_env=None):
    """Isolated strict primary daemon with the thread ledger and, by
    default, owed disclosure required. With
    ``ledger_fail`` the thread ledger boots unavailable (healthy routing), so
    publications defer their tag filing."""
    (root / "ready.json").unlink(missing_ok=True)
    env = {key: val for key, val in os.environ.items()
           if not key.startswith(("PENTACLE_", "AGENT_ORCH_")) and key not in {"TMUX", "TMUX_PANE"}}
    env.update(PENTACLE_HOST_ID="fixture-host", XDG_CONFIG_HOME=str(root / "config"),
               XDG_STATE_HOME=str(root / "state"), XDG_DATA_HOME=str(root / "data"),
               PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join(map(str, (SERVICE, SERVICE.parent, CLI))))
    if owes_required:
        env["PENTACLE_ASSISTANT_OWES_REQUIRED"] = "1"
    env.update(extra_env or {})
    argv = [sys.executable, str(SERVICE / "tests/helpers/owed_process.py"), str(root), "--ledger"]
    if ledger_fail:
        argv.append("--ledger-fail")
    with (root / "daemon.log").open("a") as log:
        child = subprocess.Popen(argv, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            def ready():
                assert child.poll() is None, (root / "daemon.log").read_text()
                path = root / "ready.json"
                return json.loads(path.read_text()) if path.exists() else None
            state = eventually(ready)
            env.update(AGENT_ORCH_WS_URL=f"ws://127.0.0.1:{state['port']}", AGENT_ORCH_STREAM_ID=SEAT,
                       AGENT_ORCH_STREAM_TOKEN=state["token"], AGENT_ORCH_RUNTIME_DIR=str(root / "cli-runtime"))

            def cli(*args, expected=0, lines=False, stdin=None):
                proc = subprocess.run([sys.executable, "-m", "agent_orch.cli", *args],
                                      env=env | {"AGENT_ORCH_TOKEN": ""}, capture_output=True, text=True, timeout=20, input=stdin)
                assert proc.returncode == expected, proc.stdout + proc.stderr
                if lines:
                    return [json.loads(line) for line in proc.stdout.splitlines()]
                return json.loads(proc.stdout.splitlines()[-1])
            yield state, cli
        finally:
            child.terminate()
            child.wait(timeout=15)
            assert child.returncode == 0, (root / "daemon.log").read_text()


def land(state, root, identity):
    """Land one ordinary operator input and return its resolved dispatch id."""
    assert asyncio.run(operator_send(state["port"], state["credential"], identity))["type"] == "send.result"

    def packet():
        path = root / "pastes.json"
        if path.exists():
            return next((row for row in json.loads(path.read_text())
                         if f"reply_to_message_id: {identity}\n" in row), None)
        return None
    wire = eventually(packet)
    # The paste precedes the delivery receipt; a stop in between leaves the route uncertain.
    eventually(lambda: query(root, "SELECT 1 FROM v2_assistant_composite_routes "
                                   "WHERE input_identity=? AND delivery_state='landed'", (identity,)))
    return wire.split("dispatch_id: ", 1)[1].splitlines()[0]


def enable_strict_tags(cli):
    cli("thread-ledger", "setting", "set", "thread.tags.required", "on", "--json")
    cli("thread-ledger", "setting", "set", "thread.tags.kinds",
        "goal,lane,management,idea,issue,general_question", "--json")


def enable_enforcement(cli):
    cli("thread-ledger", "setting", "set", "thread.first_reply_enforcement", "on", "--json")


def publication_count(root):
    return query(root, "SELECT COUNT(*) AS n FROM v2_assistant_composite_publications")[0]["n"]


def query(root, sql, params=()):
    with sqlite3.connect((root / "sessions.db").as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, params)]


def ack_args(dispatch, head_input, *members):
    args = ["assistant", "publish", "--request-id", "publish:" + dispatch + ":ack",
            "--composite-stream-id", COMPOSITE, "--dispatch-id", dispatch,
            "--reply-to-message-id", head_input,
            "--publish-kind", "status", "--response-state", "acknowledged",
            "--message", "Both noted; working them now.", "--tag", GOAL, "--tag", "issue"]
    if members:
        args += ["--reply-to-message-ids", *members]
    return args


def test_combined_acknowledgment_batches_and_leaves_finals_free(tmp_path):
    """One visible acknowledgment leaves every final key available."""
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        d1 = land(state, tmp_path, "I1")
        d2 = land(state, tmp_path, "I2")

        combined = cli(*ack_args(d1, "I1", "I1", "I2"))
        # One visible event; the ack closes no dispatch.
        assert combined.get("closed_dispatch_ids", []) == []
        receipts = {r["publication_key"]: r for r in query(tmp_path,
            "SELECT publication_key,event_id,dispatch_id,reply_to_message_id,merged_into_event_id,"
            "json_extract(canonical_payload_json,'$.response_state') AS state "
            "FROM v2_assistant_composite_publications WHERE publication_key IN (?,?)",
            ("publish:" + d1 + ":ack", "publish:" + d2 + ":ack"))}
        assert set(receipts) == {"publish:" + d1 + ":ack", "publish:" + d2 + ":ack"}
        # Both ack receipts share the one event; both are acknowledgments.
        assert {r["event_id"] for r in receipts.values()} == {combined["event_id"]}
        assert {r["state"] for r in receipts.values()} == {"acknowledged"}
        assert {r["reply_to_message_id"] for r in receipts.values()} == {"I1", "I2"}
        # The head row is visible; the member row is merged (out of visible projections).
        head, member = receipts["publish:" + d1 + ":ack"], receipts["publish:" + d2 + ":ack"]
        assert head["merged_into_event_id"] is None and member["merged_into_event_id"] == combined["event_id"]
        # No final was recorded for either dispatch: both final keys stay free.
        assert query(tmp_path,
            "SELECT 1 FROM v2_assistant_composite_routes WHERE answered_by_event_id IS NOT NULL") == []

        # Independent finals on each dispatch still succeed (finals were left free).
        for dispatch, identity in ((d1, "I1"), (d2, "I2")):
            final = cli(
                "assistant", "publish", "--request-id", "publish:" + dispatch,
                "--composite-stream-id", COMPOSITE, "--dispatch-id", dispatch,
                "--reply-to-message-id", identity, "--publish-kind", "prose",
                "--response-state", "final", "--message", "Answer to " + identity,
                "--tag", GOAL, "--tag", "issue", "--owes", "none")
            assert final["event_id"] != combined["event_id"]


def test_first_reply_gate_requires_classification_and_complete_coverage(tmp_path):
    """Refuse missing decisions and partial work replies before any visible effects."""
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d1 = land(state, tmp_path, "I1")
        d2 = land(state, tmp_path, "I2")

        # Before classification a first reply is refused with recovery, no effect.
        before = publication_count(tmp_path)
        unclassified = cli(*ack_args(d1, "I1"), expected=1)
        assert unclassified["error_code"] == "assistant_publish_classification_required"
        assert "pending-replies --dispatch-id " + d1 in unclassified["error"]
        assert publication_count(tmp_path) == before

        assert cli(*classify_args(d1, "K1", {"I1": {"tags": [GOAL, "issue"]},
                                             "I2": {"tags": [GOAL, "issue"]}}))["status"] == "committed"

        # A solo first acknowledgment on either anchor is incomplete, no effect.
        solo = cli(*ack_args(d1, "I1"), expected=1)
        assert solo["error_code"] == "assistant_publish_reply_incomplete"
        solo2 = cli(*ack_args(d2, "I2"), expected=1)
        assert solo2["error_code"] == "assistant_publish_reply_incomplete"
        assert publication_count(tmp_path) == before

        # The complete combined acknowledgment commits as one event; finals free.
        combined = cli(*ack_args(d1, "I1", "I1", "I2"))
        assert combined.get("closed_dispatch_ids", []) == []
        assert {r["reply_to_message_id"] for r in query(tmp_path,
            "SELECT reply_to_message_id FROM v2_assistant_composite_publications "
            "WHERE publication_key IN (?,?)", ("publish:" + d1 + ":ack", "publish:" + d2 + ":ack"))} == {"I1", "I2"}
        for dispatch, identity in ((d1, "I1"), (d2, "I2")):
            final = cli(
                "assistant", "publish", "--request-id", "publish:" + dispatch,
                "--composite-stream-id", COMPOSITE, "--dispatch-id", dispatch,
                "--reply-to-message-id", identity, "--publish-kind", "prose",
                "--response-state", "final", "--message", "Answer to " + identity,
                "--tag", GOAL, "--tag", "issue", "--owes", "none")
            assert final["event_id"] != combined["event_id"]


def classify_args(dispatch, request_id, inputs):
    return ["assistant", "classify", "--composite-stream-id", COMPOSITE, "--dispatch-id", dispatch,
            "--request-id", request_id, "--inputs-json", json.dumps(inputs)]


def test_pending_replies_and_classification_pass(tmp_path):
    """Classify the exact landed set and enforce stable request keys."""
    both = {"I1": {"tags": [GOAL, "issue"]}, "I2": {"tags": [GOAL, "issue"]}}
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        d1 = land(state, tmp_path, "I1")
        d2 = land(state, tmp_path, "I2")

        pending = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d1)
        assert pending["unfinished_pass"] is None
        assert sorted(pending["pending_inputs"]) == ["I1", "I2"]

        # Coverage is rechecked at commit: a subset names the missing member, no write.
        partial = cli(*classify_args(d1, "K1", {"I1": {"tags": [GOAL, "issue"]}}))
        assert partial["status"] == "coverage_mismatch" and partial["missing"] == ["I2"]

        assert cli(*classify_args(d1, "K1", both))["status"] == "committed"
        assert cli(*classify_args(d1, "K1", both))["status"] == "replayed"
        # Changed data under the same key conflicts.
        conflict = cli(*classify_args(d1, "K1", {"I1": {"tags": [GOAL]}, "I2": {"tags": [GOAL, "issue"]}}),
                       expected=1)
        assert conflict["error_code"] == "assistant_classify_conflict"


def test_competing_key_returns_existing_pass(tmp_path):
    """A second key recovers the first snapshot without absorbing new arrivals."""
    both = {"I1": {"tags": [GOAL, "issue"]}, "I2": {"tags": [GOAL, "issue"]}}
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        d1 = land(state, tmp_path, "I1")
        d2 = land(state, tmp_path, "I2")
        committed = cli(*classify_args(d1, "K1", both))
        assert committed["status"] == "committed" and committed["pass"]["request_id"] == "K1"
        # A competing key returns the owner's existing unfinished pass unchanged;
        # the reply still correlates to the caller's own request id (K2).
        competing = cli(*classify_args(d1, "K2", both))
        assert competing["status"] == "superseded" and competing["pass"]["request_id"] == "K1"
        assert competing["request_id"] == "K2"
        after = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d2)
        assert after["unfinished_pass"]["request_id"] == "K1"
        assert sorted(after["unfinished_pass"]["members"]) == ["I1", "I2"]
        assert sorted(after["unfinished_pass"]["remaining"]) == ["I1", "I2"]
        assert after["unfinished_pass"]["answered"] == []


def test_classification_recovers_after_restart_without_absorbing_arrivals(tmp_path):
    """New arrivals wait until the recovered set has its first replies."""
    both = {"I1": {"tags": [GOAL, "issue"]}, "I2": {"tags": [GOAL, "issue"]}}
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d1 = land(state, tmp_path, "I1")
        d2 = land(state, tmp_path, "I2")
        assert cli(*classify_args(d1, "K1", both))["status"] == "committed"
        land(state, tmp_path, "I3")  # a later arrival with identical tags

    with daemon(tmp_path) as (state, cli):
        # The original key replays its immutable receipt; a competing key is
        # superseded to it — both after restart.
        assert cli(*classify_args(d1, "K1", both))["status"] == "replayed"
        competing = cli(*classify_args(d1, "K2", both))
        assert competing["status"] == "superseded" and competing["pass"]["request_id"] == "K1"
        # pending-replies on any owner dispatch returns the frozen pair; I3 is a
        # separate later arrival, not part of the committed set.
        pending = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d2)
        assert pending["unfinished_pass"]["request_id"] == "K1"
        assert sorted(pending["unfinished_pass"]["members"]) == ["I1", "I2"]
        assert pending["later_arrivals"] == ["I3"]


def test_reply_set_digest_expands_and_covers_under_the_lock(tmp_path):
    """Validation cases 3/4: a --reply-set digest from pending-replies expands to
    the full classified set in the daemon (no explicit member list), commits one
    combined acknowledgment with both member receipts, replays by the stable
    selector, and rejects an unknown/stale digest."""
    both = {"I1": {"tags": [GOAL, "issue"]}, "I2": {"tags": [GOAL, "issue"]}}
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d1 = land(state, tmp_path, "I1")
        d2 = land(state, tmp_path, "I2")
        assert cli(*classify_args(d1, "K1", both))["status"] == "committed"

        pending = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d1)
        reply_sets = pending["unfinished_pass"]["reply_sets"]
        work = next(r for r in reply_sets if sorted(r["tags"]) == sorted([GOAL, "issue"]))
        assert sorted(work["members"]) == ["I1", "I2"] and work["splittable"] is False

        def ack_with_set(digest):
            return ["assistant", "publish", "--request-id", "publish:" + d1 + ":ack",
                    "--composite-stream-id", COMPOSITE, "--dispatch-id", d1,
                    "--reply-to-message-id", "I1", "--publish-kind", "status",
                    "--response-state", "acknowledged", "--message", "Both noted; on them now.",
                    "--tag", GOAL, "--tag", "issue", "--reply-set", digest]

        # An unknown digest resolves to nothing and writes no effect.
        before = publication_count(tmp_path)
        unknown = cli(*ack_with_set("rs-" + "0" * 40), expected=1)
        assert unknown["error_code"] == "assistant_publish_reply_set_unknown"
        assert publication_count(tmp_path) == before

        combined = cli(*ack_with_set(work["digest"]))
        assert combined.get("closed_dispatch_ids", []) == []
        receipts = {r["reply_to_message_id"] for r in query(tmp_path,
            "SELECT reply_to_message_id FROM v2_assistant_composite_publications "
            "WHERE publication_key IN (?,?)", ("publish:" + d1 + ":ack", "publish:" + d2 + ":ack"))}
        assert receipts == {"I1", "I2"}
        # Replay by the same stable selector returns the one event, no new effect.
        after = publication_count(tmp_path)
        assert cli(*ack_with_set(work["digest"]))["event_id"] == combined["event_id"]
        assert publication_count(tmp_path) == after


def correct_args(dispatch, request_id, inputs, revision=1):
    return ["assistant", "classify", "--correct", "--expected-revision", str(revision),
            "--composite-stream-id", COMPOSITE,
            "--dispatch-id", dispatch, "--request-id", request_id, "--inputs-json", json.dumps(inputs)]


def test_correction_bumps_revision_and_invalidates_stale_selectors(tmp_path):
    """Recalculate outstanding groups while preserving accepted receipts."""
    both = {"I1": {"tags": [GOAL, "issue"]}, "I2": {"tags": [GOAL, "issue"]}}
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d1 = land(state, tmp_path, "I1")
        d2 = land(state, tmp_path, "I2")
        assert cli(*classify_args(d1, "K1", both))["status"] == "committed"
        pending = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d1)
        stale = next(r for r in pending["unfinished_pass"]["reply_sets"]
                     if sorted(r["tags"]) == sorted([GOAL, "issue"]))["digest"]

        # Correct I2 to goal only. Member list preserved; revision advances.
        corrected = cli(*correct_args(d1, "K1", {"I2": {"tags": [GOAL]}}))
        assert corrected["status"] == "corrected"
        assert corrected["pass"]["revision"] == 2
        assert sorted(corrected["pass"]["members"]) == ["I1", "I2"]
        assert corrected["pass"]["classification"]["I2"]["tags"] == [GOAL]

        # The pre-correction selector is now stale and resolves to nothing.
        before = publication_count(tmp_path)
        bad = cli("assistant", "publish", "--request-id", "publish:" + d1 + ":ack",
                  "--composite-stream-id", COMPOSITE, "--dispatch-id", d1, "--reply-to-message-id", "I1",
                  "--publish-kind", "status", "--response-state", "acknowledged", "--message", "x",
                  "--tag", GOAL, "--tag", "issue", "--reply-set", stale, expected=1)
        assert bad["error_code"] == "assistant_publish_reply_set_unknown"
        assert publication_count(tmp_path) == before

        # The original classify key still replays its immutable receipt (now at
        # the current revision), never conflicting on the correction.
        replay = cli(*classify_args(d1, "K1", both))
        assert replay["status"] == "replayed" and replay["pass"]["revision"] == 2

        # The new exact sets are each answerable on their own: I1 is goal+issue
        # alone, I2 is goal alone.
        after = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d1)
        tagsets = sorted(sorted(r["tags"]) for r in after["unfinished_pass"]["reply_sets"])
        assert tagsets == [[GOAL], sorted([GOAL, "issue"])]
        ack1 = cli("assistant", "publish", "--request-id", "publish:" + d1 + ":ack",
                   "--composite-stream-id", COMPOSITE, "--dispatch-id", d1, "--reply-to-message-id", "I1",
                   "--publish-kind", "status", "--response-state", "acknowledged", "--message", "I1 noted.",
                   "--tag", GOAL, "--tag", "issue")
        assert ack1["event_id"]
        # I1 is now answered: correcting it is refused.
        answered = cli(*correct_args(d1, "K1", {"I1": {"tags": [GOAL]}}, revision=2), expected=1)
        assert answered["error_code"] == "assistant_classify_correction_member_answered"


def test_rollback_switch_restores_prior_reply_behavior(tmp_path):
    """Drain frozen decisions while admitting unrelated new replies in compatibility mode."""
    both = {"I1": {"tags": [GOAL, "issue"]}, "I2": {"tags": [GOAL, "issue"]}}
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d1 = land(state, tmp_path, "I1")
        d2 = land(state, tmp_path, "I2")
        assert cli(*classify_args(d1, "K1", both))["status"] == "committed"
        # Under enforcement a solo acknowledgment is incomplete.
        assert cli(*ack_args(d1, "I1"), expected=1)["error_code"] == "assistant_publish_reply_incomplete"

        # Roll back enforcement.
        cli("thread-ledger", "setting", "set", "thread.first_reply_enforcement", "off", "--json")
        # The committed pass is still readable (frozen pass drains via recovery).
        pending = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d1)
        assert pending["unfinished_pass"]["request_id"] == "K1"
        # Rollback frees new intake, never a frozen set.
        assert cli(*ack_args(d1, "I1"), expected=1)["error_code"] == "assistant_publish_reply_incomplete"
        d3 = land(state, tmp_path, "I3")
        assert cli(*ack_args(d3, "I3"))["event_id"]
        assert cli(*ack_args(d1, "I1", "I1", "I2"))["event_id"]


def test_combined_ack_owed_handoff_discovery_and_recovery(tmp_path):
    """Recover one shared promise from the original acknowledgment key."""
    both = {"I1": {"tags": [GOAL, "issue"]}, "I2": {"tags": [GOAL, "issue"]}}
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d1 = land(state, tmp_path, "I1")
        d2 = land(state, tmp_path, "I2")
        assert cli(*classify_args(d1, "K1", both))["status"] == "committed"
        ack_key = "publish:" + d1 + ":ack"
        cli(*ack_args(d1, "I1", "I1", "I2"))

        # The pass is no longer "unfinished" (both acknowledged) but its finals
        # stay discoverable by dispatch, with the stable ack key.
        pending = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d2)
        assert pending["unfinished_pass"] is None
        assert len(pending["finals_open_passes"]) == 1
        recovery = pending["finals_open_passes"][0]
        assert recovery["request_id"] == "K1"
        assert sorted(recovery["remaining_finals"]) == ["I1", "I2"]
        assert ack_key in recovery["acknowledgment_keys"]

        # Owed opened on the acknowledgment key refers to the full set; a retry
        # with the same source and label reads back the same owed id.
        owed = cli("assistant", "owed", "open", "--composite-stream-id", COMPOSITE,
                   "--label", "Shared fixture result", "--publication-key", ack_key)
        item = owed["item"]
        assert sorted(json.loads(item["source_ids"]) if isinstance(item["source_ids"], str) else item["source_ids"]) == ["I1", "I2"]
        again = cli("assistant", "owed", "open", "--composite-stream-id", COMPOSITE,
                    "--label", "Shared fixture result", "--publication-key", ack_key)
        assert again["item"]["owed_id"] == item["owed_id"]

        # Deliver both finals, then close the one promise against the later work.
        for dispatch, identity in ((d1, "I1"), (d2, "I2")):
            cli("assistant", "publish", "--request-id", "publish:" + dispatch,
                "--composite-stream-id", COMPOSITE, "--dispatch-id", dispatch,
                "--reply-to-message-id", identity, "--publish-kind", "prose",
                "--response-state", "final", "--message", "Delivered " + identity,
                "--tag", GOAL, "--tag", "issue", "--owes", "none")
        # Finals are now published: the pass drops out of finals_open discovery.
        after = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d2)
        assert after["finals_open_passes"] == []
        closed = cli("assistant", "owed", "close", item["owed_id"],
                     "--composite-stream-id", COMPOSITE, "--delivered-by", "publish:" + d1)
        assert closed["item"]["state"] == "closed"


def deferred_rows(root):
    return query(root, "SELECT publication_key,tags_json,none_reason,filed_at "
                       "FROM v2_assistant_deferred_tag_filing ORDER BY id")


def publication_tag_count(root, publication_key):
    return query(root, "SELECT COUNT(*) AS n FROM v2_thread_tags "
                       "WHERE subject_kind='publication' AND subject_id=?", (publication_key,))[0]["n"]


def test_ledger_outage_defers_tag_filing_then_reconciles(tmp_path):
    """Failed ledger startup leaves the routing and first-reply checks active."""
    both = {"I1": {"tags": [GOAL, "issue"]}, "I2": {"tags": [GOAL, "issue"]}}
    ack_key = None

    # Phase 1 — healthy ledger: settings and classification land in core storage.
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d1 = land(state, tmp_path, "I1")
        d2 = land(state, tmp_path, "I2")
        assert cli(*classify_args(d1, "K1", both))["status"] == "committed"
        ack_key = "publish:" + d1 + ":ack"

    # Phase 2 — ledger outage: enforcement still holds; the ack defers its filing.
    with daemon(tmp_path, ledger_fail=True) as (state, cli):
        assert cli(*ack_args(d1, "I1"), expected=1)["error_code"] == "assistant_publish_reply_incomplete"
        combined = cli(*ack_args(d1, "I1", "I1", "I2"))
        assert combined.get("deferred_filing") is True
        assert combined["deferred_pending"] == 1
        pending = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d1)
        replay = cli(*classify_args(d1, "K1", both))
        for result in (pending, replay, cli(*ack_args(d1, "I1", "I1", "I2"))):
            assert result["deferred_filing"] and result["deferred_pending"] == 1
        warning, = eventually(lambda: query(tmp_path, "SELECT * FROM v2_outbound_notices "
                                           "WHERE kind='assistant_filing_deferred' AND delivered_at IS NOT NULL"))
        assert warning["recipient_stream_id"] == SEAT
        assert "1 pending" in warning["body"]
        rows = deferred_rows(tmp_path)
        assert [r["publication_key"] for r in rows] == [ack_key]
        assert sorted(json.loads(rows[0]["tags_json"])) == sorted([GOAL, "issue"])
        assert rows[0]["filed_at"] is None
        # No ledger episode was written for the deferred publication.
        assert publication_tag_count(tmp_path, ack_key) == 0

    # Phase 3 — healthy restart: the deferred intent reconciles exactly once.
    with daemon(tmp_path) as (state, cli):
        pending = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d2)
        assert not pending["deferred_filing"] and pending["deferred_pending"] == 0
        assert cli(*ack_args(d1, "I1", "I1", "I2"))["duplicate"]
    rows = deferred_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["filed_at"] is not None
    assert publication_tag_count(tmp_path, ack_key) >= 1


def test_failed_first_boot_defers_source_decisions_and_survives_interruption(tmp_path):
    reason = "The request has no topic"
    inputs = {"Q": {"tags": ["general_question"]}, "N": {"tags": ["none"], "none_reason": reason}}
    with daemon(tmp_path, ledger_fail=True) as (state, cli):
        dq = land(state, tmp_path, "Q")
        dn = land(state, tmp_path, "N")
        bad = cli(*classify_args(dq, "first", inputs | {"N": {"tags": ["none"]}}), expected=1)
        assert bad["error_code"] == "assistant_classify_none_reason_required"
        saved = cli(*classify_args(dq, "first", inputs))
        assert saved["deferred_filing"] and saved["deferred_pending"] == 2
        assert cli(*correct_args(dn, "first", {"N": {"tags": ["idea"]}}), expected=1)["error_code"] == "thread_ledger_unavailable"
        answer = ack_args(dq, "Q")[:-4] + ["--tag", "general_question"]
        assert cli(*answer)["deferred_pending"] == 3
        assert not query(tmp_path, "SELECT 1 FROM sqlite_master WHERE name='v2_thread_tags'")
        warning, = query(tmp_path, "SELECT notice_id, body FROM v2_outbound_notices WHERE kind='assistant_filing_deferred'")
        assert "2 pending" in warning["body"] and reason not in warning["body"]
    with sqlite3.connect(tmp_path / "sessions.db") as conn:
        conn.execute("""CREATE TRIGGER interrupt_filing BEFORE UPDATE OF filed_at
                        ON v2_assistant_deferred_tag_filing BEGIN SELECT RAISE(ABORT,'fixture interruption'); END""")
    with daemon(tmp_path) as (state, cli):
        assert cli(*answer)["deferred_pending"] == 3
        assert not query(tmp_path, "SELECT 1 FROM v2_thread_tags")
        assert len(query(tmp_path, "SELECT 1 FROM v2_outbound_notices WHERE kind='assistant_filing_deferred'")) == 1
    with sqlite3.connect(tmp_path / "sessions.db") as conn:
        conn.execute("DROP TRIGGER interrupt_filing")
    for _ in range(2):
        with daemon(tmp_path) as (state, cli):
            assert cli(*answer)["deferred_pending"] == 0
            assert publication_count(tmp_path) == 1
            # The deferred warning can itself be filed when it shares the ledger's start second.
            rows = query(tmp_path, """SELECT subject_kind, subject_id, target_kind, none_reason
                                      FROM v2_thread_tags WHERE NOT (subject_kind='notice' AND subject_id=?)
                                      ORDER BY subject_id""", (warning["notice_id"],))
            assert rows == [
                {"subject_kind": "operator_message", "subject_id": "N", "target_kind": "none", "none_reason": reason},
                {"subject_kind": "operator_message", "subject_id": "Q", "target_kind": "general_question", "none_reason": None},
                {"subject_kind": "publication", "subject_id": f"publish:{dq}:ack",
                 "target_kind": "general_question", "none_reason": None},
            ]
            assert not query(tmp_path, "SELECT 1 FROM kv WHERE k LIKE 'assistant.filing_warning:%'")
    assert reason not in (tmp_path / "daemon.log").read_text()


def test_file_retry_uses_existing_upload_for_complete_set(tmp_path):
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d1, d2 = (land(state, tmp_path, i) for i in ("file-a", "file-b"))
        inputs = {i: {"tags": [GOAL]} for i in ("file-a", "file-b")}
        group, = cli(*classify_args(d1, "file", inputs))["pass"]["reply_sets"]
        path = tmp_path / "sample.pdf"
        path.write_bytes(b"%PDF synthetic result")
        args = ["--to", COMPOSITE, "--dispatch-id", d1, "--reply-to-message-id", "file-a",
                "--publish-kind", "prose", "--tag", GOAL, "--owes", "none"]
        upload, refusal = cli("send-file", str(path), *args, expected=1, lines=True)
        assert refusal["error_code"] == "assistant_publish_reply_incomplete"
        assert refusal["recovery_command"].endswith("pending-replies --dispatch-id " + d1)
        assert not query(tmp_path, "SELECT 1 FROM v2_attachment_refs WHERE owner_kind='publication'")
        assert publication_count(tmp_path) == 0
        retry = ["send-file", "--from-receipt", json.dumps(upload), *args, "--reply-set", group["digest"]]
        sent = cli(*retry)
        assert sent["upload_id"] == upload["upload_id"]
        assert sent["closed_dispatch_ids"] == [d2]
        assert sent["reply_to_message_ids"] == ["file-a", "file-b"]
        assert cli(*retry)["duplicate"]
        assert publication_count(tmp_path) == 2
        assert len(query(tmp_path, "SELECT 1 FROM v2_attachment_refs WHERE owner_kind='publication'")) == 1
        assert len((tmp_path / "pushes").read_text().splitlines()) == 1


@pytest.mark.parametrize("kind", ["none", "general_question"])
def test_reply_subset_validates_anchor_and_preserves_omitted_decisions(tmp_path, kind):
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        dispatch = {i: land(state, tmp_path, i) for i in ("A", "B", "C", "D", "E")}
        inputs = {i: {"tags": [kind]} for i in ("A", "B", "C")}
        if kind == "none":
            for identity, item in inputs.items():
                item["none_reason"] = "Missing subject " + identity
        inputs.update(D={"tags": [GOAL, "issue", GOAL]}, E={"tags": ["issue", GOAL]})
        args = classify_args(dispatch["A"], "map", inputs)
        reply = cli(*args[:-1], "-", stdin=args[-1])
        groups = {row["splittable"]: row for row in reply["pass"]["reply_sets"]}
        assert groups[True]["members"] == ["A", "B", "C"]
        assert groups[False]["members"] == ["D", "E"]
        work = ack_args(dispatch["D"], "D") + ["--reply-set", groups[False]["digest"]]
        assert cli(*work, "--reply-subset", "D", expected=1)["error_code"] == "assistant_publish_reply_incomplete"
        ack = ack_args(dispatch["A"], "A")[:-4] + ["--reply-set", groups[True]["digest"]]
        for invalid in (["B"], ["A", "E"]):
            assert cli(*ack, "--reply-subset", *invalid, expected=1)["error_code"] == "assistant_publish_reply_uncovered"
        assert not publication_count(tmp_path)
        first = cli(*ack, "--reply-subset", "A")
        assert first["tags"] == [kind]
        assert cli(*ack, "--reply-subset", "A")["duplicate"]
        assert cli(*ack, "--reply-subset", "A", "B", expected=1)["error_code"] == "assistant_publication_idempotency_conflict"
        pending = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", dispatch["A"])
        rest = next(g for g in pending["unfinished_pass"]["reply_sets"] if g["splittable"])
        assert rest["members"] == ["B", "C"] and rest["digest"] != groups[True]["digest"]
        joint = ack_args(dispatch["B"], "B")[:-4] + ["--reply-set", rest["digest"]]
        assert cli(*joint)["tags"] == [kind]
        if kind == "none":
            reasons = query(tmp_path, "SELECT none_reason FROM v2_thread_tags WHERE none_reason IS NOT NULL ORDER BY subject_id")
            assert [r["none_reason"] for r in reasons] == ["Missing subject " + i for i in ("A", "B", "C")]
        assert cli(*work)["closed_dispatch_ids"] == []
        assert not (tmp_path / "pushes").exists()


@pytest.mark.parametrize("size", [16, 17])
@pytest.mark.parametrize("ack", [True, False])
def test_large_reply_sets_keep_member_receipts_and_wire_limits(tmp_path, size, ack):
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        started = time.monotonic()
        ids = [f"input-{i:02}" for i in range(size)]
        dispatches = [land(state, tmp_path, i) for i in ids]
        d = dispatches[0]
        group, = cli(*classify_args(d, "all", {i: {"tags": [GOAL, "issue"]} for i in ids}))["pass"]["reply_sets"]
        base = ack_args(d, ids[0])
        if not ack:
            base[base.index("status")] = "prose"
            base[base.index("acknowledged")] = "final"
            base[3] = "publish:" + d
            base += ["--owes", "shared result", "--owes-lane", "wl-example"]
        assert cli(*base, "--reply-to-message-ids", *ids[:-1], expected=1)["error_code"] == "assistant_publish_reply_incomplete"
        for flag in ("attachment-ids", "evidence-refs"):
            failure = cli(*base, "--" + flag + "-json", json.dumps([str(i) for i in range(17)]), expected=1)
            assert failure["error_code"] == "assistant_publish_" + flag.replace("-", "_") + "_invalid"
        full = base + ["--reply-set", group["digest"]]
        if ack:
            assert cli(*full, "--owes", "later", "--owes-lane", "wl-example", expected=1)["error_code"] == "assistant_owed_publication_invalid"
        assert not publication_count(tmp_path)
        result = cli(*full)
        assert time.monotonic() - started < 60
        assert result["reply_to_message_ids"] == ids
        assert result["closed_dispatch_ids"] == ([] if ack else dispatches[1:])
        assert publication_count(tmp_path) == size
        assert {r["event_id"] for r in query(tmp_path, "SELECT event_id FROM v2_assistant_composite_publications")} == {result["event_id"]}
        if not ack:
            item, = query(tmp_path, "SELECT source_ids FROM v2_assistant_owed")
            assert sorted(json.loads(item["source_ids"])) == ids
        assert bool((tmp_path / "pushes").exists()) is not ack
    with daemon(tmp_path) as (_, cli):
        cli("thread-ledger", "setting", "set", "thread.first_reply_enforcement", "off", "--json")
        replay = cli(*full)
        assert replay["duplicate"]
        assert all(replay[k] == result[k] for k in ("event_id", "closed_dispatch_ids", "owed_id", "reply_to_message_ids"))
        if not ack:
            assert len((tmp_path / "pushes").read_text().splitlines()) == 1


def test_last_tag_removal_and_pending_corrections_use_one_history(tmp_path):
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d = land(state, tmp_path, "last")
        inputs = {"last": {"tags": [GOAL]}}
        saved = cli(*classify_args(d, "last-decision", inputs))
        stale = saved["pass"]["reply_sets"][0]["digest"]
        subject = ["--subject", "operator_message:last", "--json"]
        remove = ["thread-ledger", "tag", "remove", "--tag", GOAL, *subject]
        original = cli("thread-ledger", "tags", *subject)["episodes"]
        for reason in ([], ["--none-reason", " "], ["--none-reason", "two\nlines"], ["--none-reason", "x" * 201]):
            refusal = cli(*remove, *reason, expected=1)
            assert refusal["error_code"] in {"thread_tag_none_reason_required", "thread_tag_invalid"}
        assert cli("thread-ledger", "tags", *subject)["episodes"] == original
        added = ["thread-ledger", "tag", "add", "--tag", "none", *subject]
        assert cli(*added, expected=1)["error_code"] == "thread_tag_none_reason_required"
        reason = "No applicable subject"
        collapsed = cli(*remove, "--none-reason", reason)["episode"]
        assert (collapsed["target_kind"], collapsed["none_reason"]) == ("none", reason)
        pending = cli("assistant", "pending-replies", "--dispatch-id", d)
        corrected = pending["unfinished_pass"]
        assert corrected["revision"] == 2 and corrected["classification"]["last"]["none_reason"] == reason
        ack = ack_args(d, "last")[:-4]
        assert cli(*ack, "--reply-set", stale, expected=1)["error_code"] == "assistant_publish_reply_set_unknown"
        retry = cli(*classify_args(d, "last-decision", inputs))
        assert retry["receipt"] == saved["receipt"] and retry["pass"]["revision"] == 2
        assert cli(*ack, "--reply-set", corrected["reply_sets"][0]["digest"])["tags"] == ["none"]
        assert len(cli("thread-ledger", "tags", *subject)["episodes"]) == 2
        assert reason not in (tmp_path / "daemon.log").read_text()


def test_generated_commands_distinguish_work_sets_and_recover_partial_reply(tmp_path):
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        ids = ["one", "two", "three", "four"]
        routes = {i: land(state, tmp_path, i) for i in ids}
        pending = cli("assistant", "pending-replies", "--dispatch-id", routes["one"])
        assert pending["mode"] == "on" and pending["dispatches"] == routes
        decisions = {"one": {"tags": [GOAL]}, "two": {"tags": [GOAL, "issue"]},
                     "three": {"tags": ["goal:epic_other"]}, "four": {"tags": [GOAL]}}
        command = shlex.split(pending["classify_command"])[1:]
        for invalid in ({"tags": [GOAL], "none_reason": None}, {"tags": ["none"], "none_reason": " "},
                        {"tags": [GOAL], "unknown": True}):
            refused = cli(*command, stdin=json.dumps({**decisions, "one": invalid}), expected=1)
            assert refused["error_code"] == "assistant_classify_tags_invalid"
        saved = cli(*command, stdin=json.dumps(decisions))
        groups = {tuple(g["members"]): g for g in saved["pass"]["reply_sets"]}
        assert set(groups) == {("four", "one"), ("two",), ("three",)}
        mixed = ack_args(routes["two"], "two", "two", "one")
        assert cli(*mixed, expected=1)["error_code"] == "assistant_publish_reply_uncovered"
        ack = shlex.split(groups[("four", "one")]["ack_command"])[1:-1] + ["Received both."]
        receipt = cli(*ack)
        assert receipt["reply_to_message_ids"] == ["four", "one"]
        assert receipt["closed_dispatch_ids"] == []
    with daemon(tmp_path) as (_, cli):
        current = cli(*shlex.split(saved["recovery_command"])[1:])["unfinished_pass"]
        assert sorted(current["remaining"]) == ["three", "two"]
        assert cli(*ack)["duplicate"]
        conflict = cli(*ack[:-1], "Changed answer", expected=1)
        assert conflict["error_code"] == "assistant_publication_idempotency_conflict"
        for group in current["reply_sets"]:
            final = shlex.split(group["final_command"])[1:-1] + ["Result for " + group["members"][0]]
            assert cli(*final)["reply_to_message_ids"] == group["members"]
        assert publication_count(tmp_path) == 4


@pytest.mark.parametrize("kind", ["ack", "final"])
def test_frozen_kind_survives_ledger_recovery_without_enabling_new_decisions(tmp_path, kind):
    with daemon(tmp_path) as (_, cli):
        cli("thread-ledger", "setting", "set", "thread.tags.required", "on", "--json")
        enable_enforcement(cli)
    with daemon(tmp_path, ledger_fail=True) as (state, cli):
        dispatch = land(state, tmp_path, "question")
        args = classify_args(dispatch, "snapshot", {"question": {"tags": ["general_question"]}})
        saved = cli(*args)
        assert saved["deferred_pending"] == 1
        group, = saved["pass"]["reply_sets"]
    with daemon(tmp_path) as (state, cli):
        later = land(state, tmp_path, "later")
        pending = cli("assistant", "pending-replies", "--dispatch-id", later)
        assert not pending["deferred_pending"] and "general_question" not in pending["enabled_tags"]
        assert pending["unfinished_pass"]["reply_sets"] == [group]
        publish = [*shlex.split(group[kind + "_command"])[1:-1], "Answer"]
        accepted = cli(*publish)
        assert accepted["tags"] == ["general_question"]
        assert cli(*publish)["duplicate"]
        assert cli(*args)["receipt"] == saved["receipt"]
        denied = cli(*classify_args(later, "next", {"later": {"tags": ["general_question"]}}), expected=1)
        assert denied["error_code"] == "assistant_classify_tags_invalid"
        assert cli(*classify_args(later, "next", {"later": {"tags": [GOAL]}}))["status"] == "committed"


def test_final_after_acknowledgment_checks_all_groups_including_during_rollback(tmp_path):
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        work = [GOAL, "issue"]
        inputs = {"q": {"tags": ["general_question"]}, "n": {"tags": ["none"], "none_reason": "Greeting"},
                  "a": {"tags": work}, "b": {"tags": work}, "c": {"tags": work}, "d": {"tags": [GOAL]}}
        routes = {m: land(state, tmp_path, m) for m in inputs}
        groups = cli(*classify_args(routes["a"], "all", inputs))["pass"]["reply_sets"]
        for group in groups:
            cli(*shlex.split(group["ack_command"])[1:-1], "Noted " + group["members"][0])

        def final(anchor, *others):
            d = routes[anchor]
            return ["assistant", "publish", "--request-id", "publish:" + d, "--dispatch-id", d,
                    "--composite-stream-id", COMPOSITE, "--publish-kind", "prose", "--response-state", "final",
                    "--message", "Answer " + anchor, "--owes", "none", "--tag", GOAL, "--tag", "issue",
                    "--reply-to-message-id", anchor, "--reply-to-message-ids", anchor, *others]

        for mode in ("on", "off"):
            cli("thread-ledger", "setting", "set", "thread.first_reply_enforcement", mode, "--json")
            for mixed in (("a", "n", "q"), ("q", "a"), ("n", "a"), ("d", "a"), ("a", "d")):
                refused = cli(*final(*mixed), expected=1)
                assert refused["error_code"] == "assistant_publish_reply_uncovered"
            assert publication_count(tmp_path) == len(inputs)
            assert not (tmp_path / "pushes").exists()
        assert cli(*final("a", "c"))["closed_dispatch_ids"] == [routes["c"]]
        assert cli(*final("a", "c"))["duplicate"]
        assert not cli(*final("b"))["closed_dispatch_ids"]


@pytest.mark.parametrize("deferred", [False, True])
def test_classified_input_keeps_exact_preexisting_correction(tmp_path, deferred):
    subject = ["--subject", "operator_message:pre", "--json"]
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        dispatch = land(state, tmp_path, "pre")
        cli("thread-ledger", "tag", "add", "--tag", "management", *subject)
        original = cli("thread-ledger", "tags", *subject)["episodes"]
        assert len(original) == 1 and original[0]["origin"] == "correction"
    with daemon(tmp_path, ledger_fail=deferred) as (_, cli):
        group, = cli(*classify_args(dispatch, "pass", {"pre": {"tags": ["management"]}}))["pass"]["reply_sets"]
        cli(*shlex.split(group["ack_command"])[1:-1], "Noted")
        final = cli("assistant", "publish", "--request-id", "publish:" + dispatch,
                    "--composite-stream-id", COMPOSITE, "--dispatch-id", dispatch, "--reply-to-message-id", "pre",
                    "--publish-kind", "prose", "--response-state", "final", "--message", "Later answer",
                    "--owes", "none", "--tag", "general_question")
        assert final["deferred_filing"] is deferred
    with daemon(tmp_path) as (_, cli):
        assert cli("thread-ledger", "tags", *subject)["episodes"] == original
        assert not cli("assistant", "pending-replies", "--dispatch-id", dispatch)["deferred_pending"]


def test_delayed_correction_cannot_roll_back_a_later_decision(tmp_path):
    with daemon(tmp_path) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d = land(state, tmp_path, "a")
        land(state, tmp_path, "b")
        base = {i: {"tags": [GOAL]} for i in ("a", "b")}
        cli(*classify_args(d, "key", base))
        first = correct_args(d, "key", {"b": {"tags": ["management"]}})
        assert cli(*first)["pass"]["revision"] == 2
        second = correct_args(d, "key", {"b": base["b"]}, revision=2)
        saved = cli(*second)["pass"]
        assert saved["revision"] == 3
    with daemon(tmp_path) as (_, cli):
        conflict = cli(*first, expected=1)
        assert conflict["error_code"] == "assistant_classify_revision_conflict"
        assert "pending-replies" in conflict["error"]
        current = cli("assistant", "pending-replies", "--dispatch-id", d)["unfinished_pass"]
        assert current["revision"] == 3 and current["reply_sets"] == saved["reply_sets"]
        assert current["classification"] == base
