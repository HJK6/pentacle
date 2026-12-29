"""Work links over an isolated daemon socket and the command line: groups, recovery, restart and one synthetic result."""
import json
import sqlite3
import threading
import pytest

from smoke.test_assistant_owed_socket import eventually
from test_assistant_batched_replies import (COMPOSITE, GOAL, ack_args, classify_args, daemon, enable_enforcement,
                                            enable_strict_tags, land, query)

LINKS = {"PENTACLE_ASSISTANT_WORK_LINKS_ENABLED": "1"}
GUIDE = "spec_kerri__intro_guide"
TEXTING = "spec_kerri__named_contact_texting"


def observe(root, *specs, status="in_progress"):
    """Synthetic work-index observations written beside the isolated daemon."""
    with sqlite3.connect(root / "sessions.db", timeout=10) as conn:
        conn.execute("INSERT OR REPLACE INTO v2_work_index_state VALUES (1,?)", (json.dumps({"available": True}),))
        for spec in specs:
            member = {"spec_id": spec, "title": spec, "status": status, "terminal": status if status == "completed" else None,
                      "observation": {"quality": "fresh", "observed_at": "2026-12-16T00:00:00Z", "error": None}}
            conn.execute("INSERT OR REPLACE INTO v2_work_item_observations VALUES (?,?)",
                         (spec, json.dumps({"member": member, "last_good": {"status": status}, "source_hash": "h"})))


def land_classified(state, root, cli, name, *, none_reason=None):
    dispatch = land(state, root, name)
    tags = {"tags": ["none"], "none_reason": none_reason} if none_reason else {"tags": [GOAL, "issue"]}
    cli(*classify_args(dispatch, "pass-" + name, {name: tags}))
    return dispatch


def final_args(dispatch, head, *extra):
    return ["assistant", "publish", "--request-id", "publish:" + dispatch, "--composite-stream-id", COMPOSITE,
            "--dispatch-id", dispatch, "--reply-to-message-id", head, "--publish-kind", "prose",
            "--response-state", "final", "--message", "Working on both", "--tag", GOAL, "--tag", "issue", *extra]


def test_group_above_sixteen_links_one_promise_and_replays_across_restart(tmp_path):
    ids = [f"input-{i:02}" for i in range(17)]
    links = ["--owes", "shared result", "--owes-spec", GUIDE, "--owes-spec", TEXTING]
    with daemon(tmp_path, extra_env=LINKS) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        dispatches = [land(state, tmp_path, i) for i in ids]
        group, = cli(*classify_args(dispatches[0], "all", {i: {"tags": [GOAL, "issue"]} for i in ids}))["pass"]["reply_sets"]
        full = final_args(dispatches[0], ids[0], "--reply-set", group["digest"], *links)
        result = cli(*full)
        item, = query(tmp_path, "SELECT owed_id,source_ids,spec_id FROM v2_assistant_owed")
        assert item["owed_id"] == result["owed_id"] and sorted(json.loads(item["source_ids"])) == ids and item["spec_id"] is None
        assert [r["spec_id"] for r in query(tmp_path, "SELECT spec_id FROM v2_assistant_owed_links ORDER BY spec_id")] == [GUIDE, TEXTING]
    # Rollback to disabled and restart: the identical retry replays; a changed link set conflicts.
    with daemon(tmp_path) as (_, cli):
        replay = cli(*full)
        assert replay["duplicate"] and replay["owed_id"] == result["owed_id"]
        changed = cli(*final_args(dispatches[0], ids[0], "--reply-set", group["digest"], "--owes", "shared result",
                                  "--owes-spec", GUIDE), expected=1)
        # The stored classification digest covers the owed flags, so the conflict is caught before any owed effect.
        assert changed["error_code"] in ("assistant_publish_conflict", "assistant_publication_idempotency_conflict")
        assert len(query(tmp_path, "SELECT * FROM v2_assistant_owed_links")) == 2


def test_acknowledgment_recovered_once_with_links_and_partial_finals(tmp_path):
    both = {"I1": {"tags": [GOAL, "issue"]}, "I2": {"tags": [GOAL, "issue"]}}
    with daemon(tmp_path, extra_env=LINKS) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d1, d2 = land(state, tmp_path, "I1"), land(state, tmp_path, "I2")
        cli(*classify_args(d1, "K1", both))
        ack_key = "publish:" + d1 + ":ack"
        refused = cli(*ack_args(d1, "I1", "I1", "I2"), "--owes", "later", "--owes-spec", GUIDE, expected=1)
        assert refused["error_code"] == "assistant_owed_publication_invalid"
        cli(*ack_args(d1, "I1", "I1", "I2"))
        recovery, = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", d2)["finals_open_passes"]
        assert ack_key in recovery["acknowledgment_keys"]
        observe(tmp_path, GUIDE, TEXTING)
        opened = [cli("assistant", "owed", "open", "--composite-stream-id", COMPOSITE, "--label", "Shared result",
                      "--publication-key", ack_key, "--spec-id", spec_a, "--spec-id", spec_b)["item"]
                  for spec_a, spec_b in ((GUIDE, TEXTING), (TEXTING, GUIDE))]
        assert opened[0]["owed_id"] == opened[1]["owed_id"] and sorted(opened[0]["source_ids"]) == ["I1", "I2"]
        conflict = cli("assistant", "owed", "open", "--composite-stream-id", COMPOSITE, "--label", "Shared result",
                       "--publication-key", ack_key, "--spec-id", GUIDE, expected=1)
        assert conflict["error_code"] == "assistant_owed_conflict"
        oid = opened[0]["owed_id"]
        # Partial finals: one input answered now, the promise stays open and unmet.
        cli(*final_args(d1, "I1", "--owes", "none"))
        unmet = cli("assistant", "owed", "close", oid, "--composite-stream-id", COMPOSITE, "--delivered-by", "publish:" + d1, expected=1)
        assert unmet["error_code"] == "assistant_owed_work_unmet"
        shown = cli("assistant", "owed", "show", oid, "--composite-stream-id", COMPOSITE)["item"]
        assert shown["progress"] == "open" and shown["met"] == 0
        observe(tmp_path, GUIDE, TEXTING, status="completed")
        closed = cli(*final_args(d2, "I2", "--owes", "none", "--closes", oid))
        assert closed["closed_owed_ids"] == [oid]
        assert query(tmp_path, "SELECT state FROM v2_assistant_owed WHERE owed_id=?", (oid,))[0]["state"] == "closed"


def test_concurrent_arrival_keeps_its_own_pass(tmp_path):
    with daemon(tmp_path, extra_env=LINKS) as (state, cli):
        enable_strict_tags(cli)
        enable_enforcement(cli)
        d1 = land(state, tmp_path, "C1")
        cli(*classify_args(d1, "P1", {"C1": {"tags": [GOAL, "issue"]}}))
        observe(tmp_path, GUIDE)
        late = {}
        arrival = threading.Thread(target=lambda: late.setdefault("dispatch", land(state, tmp_path, "C2")))
        arrival.start()
        result = cli(*final_args(d1, "C1", "--owes", "result one", "--owes-spec", GUIDE))
        arrival.join(30)
        assert result.get("reply_to_message_ids") in (None, ["C1"])
        item, = query(tmp_path, "SELECT owed_id,source_ids FROM v2_assistant_owed")
        assert json.loads(item["source_ids"]) == ["C1"]
        pending = cli("assistant", "pending-replies", "--composite-stream-id", COMPOSITE, "--dispatch-id", late["dispatch"])
        assert "C2" in json.dumps(pending)


def test_synthetic_result_reaches_the_bound_desk_once(tmp_path):
    with daemon(tmp_path, extra_env=LINKS, owes_required=False) as (state, cli):
        enable_strict_tags(cli)
        d1 = land_classified(state, tmp_path, cli, "R1")
        observe(tmp_path, GUIDE, TEXTING)
        oid = cli(*final_args(d1, "R1", "--owes", "Kerri guide and texting", "--owes-spec", GUIDE, "--owes-spec", TEXTING))["owed_id"]
        observe(tmp_path, GUIDE, status="completed")
        observe(tmp_path, TEXTING, status="completed")

        def result_tells():
            rows = json.loads((tmp_path / "pastes.json").read_text()) if (tmp_path / "pastes.json").exists() else []
            return [p for p in rows if "Owed item result ready: " + oid in p] or None
        assert len(eventually(result_tells)) == 1
        eventually(lambda: query(tmp_path, "SELECT * FROM v2_assistant_owed_link_notices"))
        closed = cli("assistant", "publish", "--proactive", "--request-id", "result-kerri", "--composite-stream-id", COMPOSITE,
                     "--publish-kind", "prose", "--note-type", "result", "--ref", "owed:" + oid, "--message", "Both are done",
                     "--tag", GOAL, "--closes", oid)
        assert closed["closed_owed_ids"] == [oid]
        assert len(result_tells()) == 1


def test_ledger_outage_still_records_links_with_the_publication(tmp_path):
    with daemon(tmp_path, extra_env=LINKS, owes_required=False, ledger_fail=True) as (state, cli):
        d1 = land_classified(state, tmp_path, cli, "L1", none_reason="No work lane applies")
        result = cli("assistant", "publish", "--request-id", "publish:" + d1, "--composite-stream-id", COMPOSITE,
                     "--dispatch-id", d1, "--reply-to-message-id", "L1", "--publish-kind", "prose", "--response-state", "final",
                     "--message", "Working on it", "--owes", "result", "--owes-spec", GUIDE, "--owes-shipped", TEXTING,
                     "--tag", "none", "--none-reason", "No work lane applies")
        assert [(r["spec_id"], r["requirement"]) for r in query(tmp_path, "SELECT spec_id,requirement FROM v2_assistant_owed_links "
                "WHERE owed_id=? ORDER BY spec_id", (result["owed_id"],))] == [(GUIDE, "accepted"), (TEXTING, "shipped")]


def test_relink_and_queue_through_the_command_line(tmp_path):
    with daemon(tmp_path, extra_env=LINKS, owes_required=False) as (state, cli):
        enable_strict_tags(cli)
        d1 = land_classified(state, tmp_path, cli, "Q1")
        observe(tmp_path, GUIDE, TEXTING)
        oid = cli(*final_args(d1, "Q1", "--owes", "Kerri guide", "--owes-spec", GUIDE))["owed_id"]
        relinked = cli("assistant", "owed", "relink", oid, "--composite-stream-id", COMPOSITE, "--add-spec-id", TEXTING,
                       "--reason", "texting is part of the same promise")["item"]
        assert sorted(link["spec_id"] for link in relinked["links"]) == [GUIDE, TEXTING]
        queue = cli("assistant", "owed", "queue", "--composite-stream-id", COMPOSITE)
        assert {row["spec_id"] for row in queue["rows"]} >= {GUIDE, TEXTING}
        assert [p["owed_id"] for p in queue["promises"]] == [oid]


@pytest.mark.parametrize("upgrade", [False, True], ids=["fresh", "upgrade"])
def test_default_requires_disposition_from_current_cli(tmp_path, upgrade):
    if upgrade:
        with daemon(tmp_path, owes_required=False, extra_env={"PENTACLE_ASSISTANT_OWES_REQUIRED": "0"}) as (state, cli):
            first = final_args(land_classified(state, tmp_path, cli, "first"), "first")
            original = cli(*first)
    with daemon(tmp_path, owes_required=False) as (state, cli):
        if upgrade:
            replay = cli(*first)
            assert replay["duplicate"] and replay["event_id"] == original["event_id"]
        args = final_args(land_classified(state, tmp_path, cli, "next"), "next")
        refusal = cli(*args, expected=1)
        assert refusal["error_code"] == "assistant_publish_owes_required"
        assert cli(*args, "--owes", "none")["owed_id"] is None
