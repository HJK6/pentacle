"""Real server verbs, receipt custody and filing tick with fake pane transport."""
from hashlib import sha256
import json

import pytest

from ledger import CONTEXT_COMPACT_COMMAND
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_peer_ingress import setup_filing
import thread_tags as tags

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
OPERATOR = {"operator_authenticated": True, "operator_principal": "operator:fixture"}


async def entries(h):
    def read(conn):
        return {(row["subject_kind"], row["subject_stream"], row["subject_id"]):
                (row["author"], json.loads(row["pointer_json"]))
                for row in conn.execute("SELECT * FROM v2_thread_entries")}
    return await h.store.read_feature(read)


def test_operator_send_keeps_source_and_files_confirmed_other_recipient(tmp_path):
    async def journey(h):
        _, filing = await setup_filing(h)
        observed = await h.server._on_send({
            "stream_id": SEAT_B, "text":"Operator readback fixture", "request_id":"op-other", "_auth_context":OPERATOR})
        assert observed["submission_confirmed"] and h.inputs_at(SEAT_B) == 1
        receipt = await h.store.get_send_receipt(SEAT_B, "op-other")
        assert receipt["actor_trusted"] and receipt["actor_stream_id"] == "operator:fixture"
        await filing.tick()
        result = await entries(h)
        expected = ("direct_message", SEAT_B, "op-other")
        assert expected in result, "operator source control did not file"
        decisions = [row for subject, row in result.items() if subject[0]=="delivery"]
        assert any(pointer["sources"] == [list(expected)] and pointer["cohort"] == "other"
                   for _, pointer in decisions), "confirmed ordinary operator send lacks its exact delivery"
    _run(tmp_path, journey, front_desk=True)


def test_authenticated_operator_tell_has_distinct_direct_message_source(tmp_path):
    async def journey(h):
        ledger, filing = await setup_filing(h)
        observed = await h.server._on_tell({
            "to_stream_id":SEAT_A,"text":"Operator tell fixture","tell_id":"op-tell","_auth_context":OPERATOR})
        assert observed["submission_confirmed"] and h.inputs_at(SEAT_A) == 1
        receipt = await h.store.get_tell_delivery("op-tell")
        assert receipt["delivery"]["sender_kind"]=="operator" and receipt["delivery"]["sender_verified"] is True
        await filing.tick()
        result = await entries(h)
        assert ("delivery","","tell:op-tell") in result, "existing tell delivery control did not file"
        subject = ("direct_message", SEAT_A, "tell:op-tell")
        assert subject in result, "authenticated operator tell lacks its direct-message source"
        assert result["delivery", "", "tell:op-tell"][1]["sources"] == [list(subject)]
        await ledger.request("rebuild", {}, OPERATOR)
        rebuilt = await entries(h)
        assert rebuilt[subject] == result[subject]
        assert rebuilt["delivery", "", "tell:op-tell"][1]["sources"] == [list(subject)]
    _run(tmp_path, journey, front_desk=True)


def test_authenticated_self_compact_files_verified_actor_on_its_own_attempt(tmp_path):
    async def journey(h):
        _, filing = await setup_filing(h)
        observed = await h.server._on_compact({
            "request_id":"compact-red",
            "_auth_context":{"token_verified":True,"stream_id":SEAT_A,"session_generation":h.gen[SEAT_A]}})
        assert observed["submission_confirmed"] and observed["type"]=="compact.ok"
        assert h.tmux.inputs == [(SEAT_A.split(":",1)[1], CONTEXT_COMPACT_COMMAND)]
        request = observed["send_request_id"]
        receipt = await h.store.get_send_receipt(SEAT_A, request)
        assert receipt["actor_trusted"] and receipt["actor_stream_id"]==SEAT_A
        await filing.tick()
        result = await entries(h)
        assert any(subject[0]=="delivery" for subject in result), "existing compact delivery control did not file"
        source = result.get(("tell",SEAT_A,"send:"+request))
        assert source and source[0] == SEAT_A, "exact authenticated compact is not credited to its actual actor"
        assert source[1]["producer"] == "compact"
        assert source[1]["sender_generation"] == h.gen[SEAT_A]
        def receipts(conn):
            return [json.loads(row[0]).get("_direct_input_origin") for row in conn.execute(
                "SELECT meta_json FROM v2_send_receipts WHERE request_id=? ORDER BY rowid", (request,))]
        expected = {"producer": "compact", "actor_stream_id": SEAT_A, "actor_generation": h.gen[SEAT_A]}
        assert await h.store.read_feature(receipts) == [expected] * 3
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("first", ["tell", "send"])
def test_operator_source_collision_preserves_first_filed_receipt(tmp_path, first):
    async def journey(h):
        ledger, filing = await setup_filing(h)

        async def tell():
            return await h.server._on_tell({
                "to_stream_id": SEAT_A, "text": "Operator tell", "tell_id": "collision",
                "_auth_context": OPERATOR,
            })

        async def send():
            return await h.server._on_send({
                "stream_id": SEAT_A, "text": "Operator send", "request_id": "tell:collision",
                "_auth_context": OPERATOR,
            })

        for write in (tell, send) if first == "tell" else (send, tell):
            result = await write()
            assert result["submission_confirmed"]
            await filing.tick()
        source = ("direct_message", SEAT_A, "tell:collision")
        stored = await entries(h)
        pointer = stored[source][1]
        assert ("tell_id" if first == "tell" else "receipt_rowid") in pointer
        deliveries = [value[1] for subject, value in stored.items() if subject[0] == "delivery"]
        assert sorted(record.get("source_gap") or "" for record in deliveries) == [
            "", "direct_message_identity_collision",
        ]
        assert h.inputs_at(SEAT_A) == 2
        await ledger.request("rebuild", {}, OPERATOR)
        assert (await entries(h))[source][1] == pointer

    _run(tmp_path, journey, front_desk=True)


def test_exact_send_replay_keeps_receipt_ids_and_is_rebuildable(tmp_path, monkeypatch):
    from store import Store
    import test_send_semantics

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(tmp_path / "sessions.db"))

    async def journey(h):
        ledger, filing = await setup_filing(h)

        def fence(conn):
            with conn:
                conn.execute("UPDATE v2_thread_filing_state SET position=1000 WHERE source='direct_input_started'")

        await h.store.submit(fence)
        operator = await h.server._on_send({
            "stream_id": SEAT_B, "text": "Historical operator send", "request_id": "old-operator",
            "_auth_context": OPERATOR,
        })

        async def compact(key):
            return await h.server._on_compact({
                "request_id": key,
                "_auth_context": {"token_verified": True, "stream_id": SEAT_A,
                                  "session_generation": h.gen[SEAT_A]},
            })

        selected = await compact("old-selected")
        unselected = await compact("old-unselected")
        assert all(result["submission_confirmed"] for result in (operator, selected, unselected))

        def old_receipts(conn):
            with conn:
                conn.execute("""UPDATE v2_send_receipts SET meta_json=json_remove(meta_json,'$._direct_input_origin')
                    WHERE request_id IN (?,?)""", (selected["send_request_id"], unselected["send_request_id"]))
            keys = []
            for category, recipient, request in (("operator_send", SEAT_B, "old-operator"),
                                                 ("compact_self_input", SEAT_A, selected["send_request_id"])):
                rows = tags.receipt_rows(conn, request, recipient).fetchall()
                row = next(row for row in rows if row["state"] == "landed")
                keys.append({"class": category, "to_stream_id": recipient, "request_id": request,
                             "receipt_id": row["receipt_id"], "receipt_rowid": row["receipt_rowid"],
                             "delivery_id": "send:" + rows[0]["receipt_id"]})
            return keys

        keys = await h.store.submit(old_receipts)
        await filing.tick()
        prior = await entries(h)
        selected_subject = ("tell", SEAT_A, "send:" + selected["send_request_id"])
        unselected_subject = ("tell", SEAT_A, "send:" + unselected["send_request_id"])
        assert prior[selected_subject][0] == prior[unselected_subject][0] == ""
        assert ("delivery", "", keys[0]["delivery_id"]) not in prior
        content = json.dumps({"format": "direct_send_replay_keys_v1", "keys": keys}).encode()
        digest = sha256(content).hexdigest()
        home = tmp_path / "direct-tell-receipt-sources" / "send-replay"
        home.mkdir(parents=True)
        (home / (digest + ".json")).write_bytes(content)
        await filing.tick()
        readback = await entries(h)
        assert readback[selected_subject][0] == SEAT_A
        selected_pointer = readback[selected_subject][1]
        assert selected_pointer["sender_generation"] is None
        assert selected_pointer["placement"]["unknown"] == "sender_generation_unavailable"
        assert selected_pointer["send_replay_sha"] == digest
        assert readback[unselected_subject] == prior[unselected_subject]
        for key in keys:
            assert readback["delivery", "", key["delivery_id"]][1]["send_replay_sha"] == digest
        audit = await ledger.request("audit", {}, OPERATOR)
        assert audit["delivery_coverage"]["direct_send_replay"][digest]["counts"] == {"filed": 2}
        await filing.tick()
        assert await entries(h) == readback
        rebuilt = await ledger.request("rebuild", {}, OPERATOR)
        assert not rebuilt["missing"]
        projected = await entries(h)
        assert projected[selected_subject] == readback[selected_subject]
        for key in keys:
            assert projected["delivery", "", key["delivery_id"]][1]["send_replay_sha"] == digest
        assert h.inputs_at(SEAT_A) == 2
        assert h.inputs_at(SEAT_B) == 1
        (home / (digest + ".json")).rename(home / "receipt-backup")
        audit = await ledger.request("audit", {}, OPERATOR)
        assert audit["delivery_coverage"]["direct_send_replay_gaps"] == {
            digest: "send_replay_manifest_unavailable",
        }
        rebuilt = await ledger.request("rebuild", {}, OPERATOR)
        assert rebuilt["missing"]["tell"] == 1
        assert rebuilt["missing"]["delivery"] == 2
        assert h.inputs_at(SEAT_A) == 2
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)


def test_operator_tell_before_activation_stays_on_named_gap_line(tmp_path):
    async def journey(h):
        ledger, filing = await setup_filing(h)

        def fence(conn):
            with conn:
                conn.execute("""UPDATE v2_thread_filing_state SET happened_at='2100-01-01T00:00:00Z'
                             WHERE source='direct_input_started'""")

        await h.store.submit(fence)
        result = await h.server._on_tell({
            "to_stream_id": SEAT_A, "text": "Historical operator tell", "tell_id": "old-operator",
            "_auth_context": OPERATOR,
        })
        assert result["submission_confirmed"]
        await filing.tick()
        stored = await entries(h)
        assert ("direct_message", SEAT_A, "tell:old-operator") not in stored
        pointer = stored["delivery", "", "tell:old-operator"][1]
        assert pointer["source_gap"] == "operator_tell_source_out_of_scope"
        await ledger.request("rebuild", {}, OPERATOR)
        assert await entries(h) == stored

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("conflict", ["generation", "target", "actor", "pending"])
def test_outside_cohort_operator_send_requires_exact_settled_attempt(tmp_path, conflict):
    async def journey(h):
        _, filing = await setup_filing(h)
        result = await h.server._on_send({
            "stream_id": SEAT_B, "text": "Operator input", "request_id": "conflicted",
            "_auth_context": OPERATOR,
        })
        assert result["submission_confirmed"]

        def change_receipt(conn):
            with conn:
                if conflict == "generation":
                    conn.execute("""UPDATE v2_send_receipts SET
                        meta_json=json_set(meta_json,'$._input_proof.proof_generation','other-generation')
                        WHERE request_id='conflicted' AND state='accepted'
                          AND json_type(meta_json,'$._input_proof')='object'""")
                elif conflict == "target":
                    conn.execute("""UPDATE v2_send_receipts SET
                        meta_json=json_set(meta_json,'$._input_proof.to_stream_id',?)
                        WHERE request_id='conflicted' AND state='landed'""", (SEAT_A,))
                elif conflict == "actor":
                    conn.execute("""UPDATE v2_send_receipts SET actor_trusted=0
                        WHERE request_id='conflicted' AND state='accepted'""")
                else:
                    conn.execute("""UPDATE v2_send_receipts SET submission_confirmed=0
                        WHERE request_id='conflicted' AND state='landed'""")

        await h.store.submit(change_receipt)
        await filing.tick()
        stored = await entries(h)
        assert not any(subject[0] == "delivery" for subject in stored)
        assert h.inputs_at(SEAT_B) == 1

    _run(tmp_path, journey, front_desk=True)
