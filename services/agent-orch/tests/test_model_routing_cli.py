"""Model routing shapes and preflight at the public CLI boundary."""

from __future__ import annotations

import hashlib
import json

import pytest

from agent_orch import cli, config as config_module, wsclient
from agent_orch.config import Config

SPEC = "spec_example__routing"
QA_FIELDS = ["--qa-spec-id", SPEC, "--qa-surface", "routing", "--qa-cycle", "1"]
CANDIDATE = "ab" * 20
QA_ORIGIN = ["--review-candidate", CANDIDATE, "--producer", "node-a:builder@g1"]
WORK = ["--role", "worker", "--complexity", "medium", "--spec-id", SPEC]
ADD = ["schedule", "recurring", "add", "--name", "Weekly checks", "--every", "daily",
       "--at-time", "02:00", "--initial-prompt", "Run checks.", "--spec-id", SPEC]
LEGACY_TUPLE = {"provider", "model", "effort", "schema",
                "requested_provider", "requested_model", "requested_effort"}


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def unexpected_connection(*_args, **_kwargs):
        pytest.fail("routing tests require an explicitly mocked transport")

    monkeypatch.setattr(wsclient.websockets, "connect", unexpected_connection)
    monkeypatch.delenv("AGENT_ORCH_INTERNAL_LEADER_STREAM_ID", raising=False)


@pytest.fixture
def calls(monkeypatch, tmp_path):
    captured = []
    config = Config("ws://unused", "", "node-b", tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda: config)
    monkeypatch.setattr(config_module, "load_config", lambda: config)
    monkeypatch.setattr(cli, "discover_leader_stream_id_short", lambda _: "node-a:lead")
    monkeypatch.setattr(cli.role_baseline, "load_role_baseline", lambda *_: None)

    async def rpc(_config, payload, *, timeout):
        captured.append(dict(payload))
        return {"type": payload["type"] + ".ok"}

    async def send(_config, payload, *, timeout):
        captured.append(dict(payload))
        return {"type": "send.result", "delivery": "landed"}

    monkeypatch.setattr(cli, "spawn_once", rpc)
    monkeypatch.setattr(cli, "schedule_once", rpc)
    monkeypatch.setattr(cli, "send_once", send)
    monkeypatch.setattr(wsclient, "_one_shot_rpc",
                        lambda config, payload, **kwargs: rpc(config, payload, timeout=kwargs["timeout"]))
    return captured


@pytest.mark.parametrize("extra,kind", [
    ([], "spawn"),
    (["--delay", "10m"], "schedule.insert"),
])
def test_routed_spawn_keeps_lineage_and_account(calls, extra, kind):
    assert cli.main(["spawn", *WORK, "--risk", "elevated", "--routing-revision", "4",
                     "--account", "test-account", "--objective", "Run checks", *extra]) == 0
    [request] = calls
    assert request["type"] == kind
    assert request["account"] == "test-account"
    assert request["parent_stream_id"] == "node-a:lead"
    assert request["role"] == "worker" and request["spec_id"] == SPEC
    assert not LEGACY_TUPLE & request.keys()
    assert request["routing"] == {"version": 1, "complexity": "medium", "risk": "elevated",
                                  "expected_revision": 4}


def test_handoff_retries_use_the_original_key_and_send_changed_intent(calls, monkeypatch):
    def fail_lookup(*_args, **_kwargs):
        raise AssertionError("routed handoff must not resolve the source profile")

    monkeypatch.setattr(cli, "_handoff_source_row", fail_lookup)
    args = ["spawn", "--handoff", "--phase", "spec", "--complexity", "medium", "--initial-prompt", "Continue."]
    assert cli.main(args) == 0
    key = calls[-1]["idempotency_key"]
    assert cli.main([*args, "--idempotency-key", key]) == 0
    assert cli.main([*args, "--idempotency-key", key, "--complexity", "high"]) == 0
    assert cli.main([*args, "--complexity", "high"]) == 0
    original, exact_retry, changed, fresh = calls
    assert original["phase"] == "spec"
    assert original["handoff_from_stream_id"] == "node-a:lead"
    assert "parent_stream_id" not in original
    assert not LEGACY_TUPLE & original.keys()
    assert {k: v for k, v in original.items() if k != "request_id"} == {
        k: v for k, v in exact_retry.items() if k != "request_id"
    }
    assert changed["idempotency_key"] == key
    assert changed["routing"]["complexity"] == "high"
    assert fresh["idempotency_key"] != key


def test_routed_handoff_retry_reuses_an_uploaded_prompt(calls, monkeypatch, tmp_path):
    prompt = tmp_path / "brief.txt"
    prompt.write_text("Continue the work.\n" * 1000)
    uploads = []

    async def upload(_config, data, *, timeout):
        uploads.append(data)
        assert len(uploads) == 1, "the retired source cannot upload a second prompt"
        return {"type": "upload_prompt_blob.ok", "prompt_blob_sha": hashlib.sha256(data).hexdigest()}

    monkeypatch.setattr(cli, "upload_prompt_blob_once", upload)
    args = ["spawn", "--handoff", "--complexity", "medium", "--initial-prompt-file", str(prompt)]
    assert cli.main(args) == 0
    key = calls[-1]["idempotency_key"]
    assert cli.main([*args, "--idempotency-key", key]) == 0
    first, retry = calls
    assert first["initial_prompt_blob_sha"] == retry["initial_prompt_blob_sha"]
    assert {k: v for k, v in first.items() if k != "request_id"} == {
        k: v for k, v in retry.items() if k != "request_id"
    }


@pytest.mark.parametrize("override,expected", [
    (["--provider", "codex"], {"provider": "codex"}),
    (["--effort", "high"], {"effort": "high"}),
    (["--provider", "claude", "--model", "example-model", "--effort", "low"],
     {"provider": "claude", "model": "example-model", "effort": "low"}),
])
def test_explicit_override_is_nested_and_never_prefilled(calls, override, expected):
    assert cli.main(["spawn", "--top-level", *WORK, *override, "--model-reason", "Reviewed exception",
                     "--model-authority-ref", "receipt-1"]) == 0
    [request] = calls
    assert not LEGACY_TUPLE & request.keys()
    assert request["routing"] == {"version": 1, "complexity": "medium", "override": {
        **expected, "reason": "Reviewed exception", "authority_ref": "receipt-1",
    }}


@pytest.mark.parametrize("args", [
    ["spawn", "--provider", "codex", "--risk", "elevated"],
    ["spawn", "--complexity", "medium", "--model-reason", "Reason"],
    ["spawn", "--complexity", "medium", "--provider", "codex", "--model-authority-ref", "receipt-1"],
    ["spawn", "--complexity", "medium", "--model", "example-model",
     "--model-reason", "Reason", "--model-authority-ref", "receipt-1"],
    ["spawn", "--complexity", "medium", "--provider", "cursor",
     "--model-reason", "Reason", "--model-authority-ref", "receipt-1"],
    ["spawn", "--complexity", "medium", "--resume", "session-1"],
    ["spawn", "--complexity", "medium", "--role", "qa"],
    ["spawn", "--complexity", "medium", *QA_FIELDS],
    ["spawn", "--complexity", "medium", *QA_ORIGIN],
    ["spawn", "--complexity", "medium", *QA_FIELDS, *QA_ORIGIN,
     "--producer", "node-a:builder@g1"],
    ["send", "node-b:qa", "1", "Review.", "--complexity", "medium"],
    ["send", "assistant", "1", "Review.", "--complexity", "medium", *QA_FIELDS, *QA_ORIGIN],
    ["send", "node-b:qa", "1", "Review.", "--provider", "codex"],
    [*ADD],
])
def test_incomplete_or_conflicting_intent_is_refused_locally(calls, args, capsys):
    assert cli.main(args) == 2
    assert calls == []
    assert capsys.readouterr().err


@pytest.mark.parametrize("flags", [
    ["--complexity", "extreme"],
    ["--complexity", "medium", "--risk", "unknown"],
    ["--complexity", "medium", "--routing-revision", "-1"],
    ["--complexity", "medium", "--review-candidate", "bad-digest"],
    ["--complexity", "medium", "--producer", "node-a:builder"],
    ["--complexity", "medium", "--producer", "node-a:builder@bad generation"],
])
def test_malformed_values_fail_in_the_parser(calls, flags):
    with pytest.raises(SystemExit) as exc:
        cli.main(["spawn", *flags])
    assert exc.value.code == 2
    assert calls == []


@pytest.mark.parametrize("extra", [[], ["--delay", "10m"]])
def test_qa_spawn_keeps_scope_and_attestation(calls, extra):
    assert cli.main(["spawn", "--complexity", "high", "--role", "qa", "--phase", "qa",
                     "--spec-id", SPEC, *QA_FIELDS, *QA_ORIGIN, *extra]) == 0
    [request] = calls
    assert request["qa_spec_id"] == SPEC
    assert request["qa_surface"] == "routing" and request["qa_cycle"] == 1
    assert request["role"] == "qa" and request["phase"] == "qa"
    assert request["routing"] == {
        "version": 1, "complexity": "high", "candidate": CANDIDATE,
        "producers": [{"stream_id": "node-a:builder", "generation": "g1"}],
    }


def test_recurring_add_and_update_send_only_intent_and_explicit_fields(calls, monkeypatch):
    def fail_resolver(*_args, **_kwargs):
        raise AssertionError("routed recurring work must not prefill a tuple")

    monkeypatch.setattr(cli, "resolve_fresh_spawn", fail_resolver)
    assert cli.main([*ADD, "--complexity", "routine", "--role", "worker", "--account", "test-account"]) == 0
    assert cli.main(["schedule", "recurring", "set", "rule-1", "--complexity", "high"]) == 0
    add, update = calls
    assert add["type"] == "schedule.recurring.create"
    assert (add["target_host"], add["from_stream_id"], add["account"]) == (
        "node-b", "node-a:lead", "test-account"
    )
    assert add["routing"] == {"version": 1, "complexity": "routine"}
    assert update["type"] == "schedule.recurring.update" and update["recurring_id"] == "rule-1"
    assert update["routing"] == {"version": 1, "complexity": "high"}
    assert "target_host" not in update
    assert all(not LEGACY_TUPLE & request.keys() for request in calls)


def test_qa_send_carries_exact_review_scope_and_stable_request_id(calls):
    args = ["send", "node-b:qa", "7", "Review.", "--complexity", "medium", *QA_FIELDS, *QA_ORIGIN,
            "--producer", "node-a:author@g2"]
    assert cli.main(args) == 0
    assert cli.main([*args, "--retry"]) == 0
    assert cli.main([*args, "--review-candidate", "ab" * 32]) == 0
    assert cli.main([*args, "--request-id", "explicit-request"]) == 0
    original, retry, changed, explicit = calls
    assert original["request_id"] == retry["request_id"]
    assert original["request_id"] != changed["request_id"]
    assert explicit["request_id"] == "explicit-request"
    assert original["from_stream_id"] == "node-a:lead"
    assert (original["host"], original["session_name"], original["msg_id"]) == ("node-b", "qa", 7)
    assert original["qa_spec_id"] == SPEC and original["qa_cycle"] == 1
    assert original["routing"] == {
        "version": 1, "complexity": "medium", "candidate": CANDIDATE,
        "producers": [{"stream_id": "node-a:author", "generation": "g2"},
                      {"stream_id": "node-a:builder", "generation": "g1"}],
    }
    assert not LEGACY_TUPLE & original.keys()


@pytest.mark.parametrize("command,role", [
    (["spawn", *WORK, "--initial-prompt-file", "/missing/prompt"], "worker"),
    (["spawn", *WORK, "--delay", "10m"], "worker"),
    (["spawn", "--handoff", *WORK], "worker"),
    (ADD + ["--complexity", "medium"], "worker"),
    (["schedule", "recurring", "set", "rule-1", "--complexity", "medium"], "worker"),
    (["send", "node-b:qa", "7", "Review.", "--complexity", "medium", *QA_FIELDS, *QA_ORIGIN], "qa"),
])
def test_dry_run_uses_only_read_only_preview(calls, monkeypatch, command, role):
    def fail_capture(*_args, **_kwargs):
        raise AssertionError("routing preview must not read or upload a dispatch prompt")

    monkeypatch.setattr(cli, "_capture_initial_prompt", fail_capture)
    assert cli.main([*command, "--dry-run"]) == 0
    [preview] = calls
    assert preview["type"] == "model_routing" and preview["action"] == "preview"
    assert preview["use_requester"] is True
    [case] = preview["cases"]
    assert (case["role"], case["complexity"], case["host"]) == (role, "medium", "node-b")
    assert not {"from_stream_id", "initial_prompt", "routing", "session_name", "recurring_id"} & preview.keys()


def test_policy_admin_and_preview_request_shapes(calls, tmp_path):
    policy = {"version": 1, "roles": {}}
    snapshot = tmp_path / "fixture-policy.json"
    snapshot.write_text(json.dumps(policy))
    cases = [{"role": "qa", "phase": "qa", "complexity": "medium", "producer_providers": ["codex"]}]
    case_file = tmp_path / "fixture-cases.json"
    case_file.write_text(json.dumps(cases))
    digest = "0a" * 32

    def run(*args):
        assert cli.main(["model-routing", *args]) == 0
        result = calls[-1].copy()
        assert result.pop("type") == "model_routing"
        return result

    assert run("get")["action"] == "get"
    assert run("history")["action"] == "history"
    assert run("differences")["action"] == "differences"
    switch = run("focus", "codex", "--confirm-policy", digest)
    assert switch["action"] == "focus" and switch["provider"] == "codex" and "mode" not in switch
    authorization = run("authorize-focus", "--expected-revision", "3", "--mode", "compare",
                        "--confirm-policy", digest, "--confirm-source", digest,
                        "--policy-file", str(snapshot), "--reason", "Fixture approval")
    assert authorization["action"] == "authorize_focus" and authorization["policy"] == policy
    assert run("decision", "decision-1")["decision_id"] == "decision-1"
    preview = run("preview", "--mode", "enforce", "--policy-file", str(snapshot),
                  "--cases-file", str(case_file))
    assert "use_requester" not in preview
    assert (preview["mode"], preview["policy"], preview["cases"]) == ("enforce", policy, cases)
    target = run("preview", "--target-revision", "1")
    assert target["target_revision"] == 1 and "cases" not in target
    active = run("preview", "--mode", "compare")
    assert active["mode"] == "compare" and "policy" not in active and "cases" not in active
    interactive = run("preview", "--role", "qa", "--phase", "spec", "--complexity", "high", "--host", "node-b")
    assert interactive["use_requester"] is True
    assert interactive["cases"] == [{"role": "qa", "phase": "spec", "complexity": "high", "host": "node-b"}]
    publish = run("publish", "--expected-revision", "4", "--policy-file", str(snapshot), "--mode", "enforce",
                  "--reason", "Review complete", "--request-id", "publish-4", "--confirm-policy", digest)
    assert publish == {"action": "publish", "expected_revision": 4, "policy": policy, "mode": "enforce",
                       "reason": "Review complete", "request_id": "publish-4", "confirm_policy": digest}
    rollback = run("rollback", "--expected-revision", "5", "--target-revision", "2",
                   "--reason", "Restore prior routes", "--request-id", "rollback-5", "--confirm-policy", digest)
    assert rollback == {"action": "rollback", "expected_revision": 5, "target_revision": 2,
                        "reason": "Restore prior routes", "request_id": "rollback-5", "confirm_policy": digest}
    approval = run("approve", "--expected-revision", "5", "--host", "node-b", "--spec-id", SPEC,
                   "--phase", "spec",
                   "--role", "worker", "--provider", "codex", "--model", "example-model", "--effort", "high",
                   "--stream-id", "node-a:lead", "--generation", "g1", "--authority-ref", "receipt-1",
                   "--spawn-key", "key-1", "--reason", "Scoped approval", "--expires-at", "1800000000",
                   "--request-id", "approve-5")
    assert approval == {
        "action": "approve", "expected_revision": 5, "host": "node-b", "spec_id": SPEC, "role": "worker",
        "phase": "spec",
        "provider": "codex", "model": "example-model", "effort": "high", "stream_id": "node-a:lead",
        "generation": "g1", "authority_ref": "receipt-1", "spawn_key": "key-1", "reason": "Scoped approval",
        "expires_at": 1800000000, "request_id": "approve-5",
    }


def test_policy_invalid_inputs_do_not_reach_rpc(calls, tmp_path):
    invalid = tmp_path / "invalid.json"
    invalid.write_text('["invalid"]')
    valid = tmp_path / "policy.json"
    valid.write_text("{}")
    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text('{"roles": {}, "roles": {}}')
    for args in (
        ["preview", "--policy-file", str(invalid)],
        ["preview", "--policy-file", str(duplicate)],
        ["preview", "--cases-file", str(invalid)],
        ["preview", "--target-revision", "1", "--policy-file", str(valid)],
        ["preview", "--target-revision", "1", "--mode", "enforce"],
        ["preview", "--complexity", "medium", "--cases-file", str(invalid)],
        ["publish", "--expected-revision", "4", "--policy-file", str(valid), "--mode", "enforce",
         "--reason", "Reviewed"],
    ):
        assert cli.main(["model-routing", *args]) == 2
    assert calls == []


@pytest.mark.parametrize("identity", ["seat", "operator_bearer", "operator_envelope"])
def test_policy_rpc_uses_existing_authenticated_wire(monkeypatch, tmp_path, identity, capsys):
    from send_boundary_capture import Connection, ENVELOPE, Socket

    envelope = identity == "operator_envelope"
    socket = Socket(envelope=envelope)
    monkeypatch.setattr(wsclient.websockets, "connect", lambda *_args, **_kwargs: Connection(socket))
    config = Config("ws://unused", ENVELOPE if envelope else "operator-fixture", "node-a", tmp_path)
    monkeypatch.setattr(config_module, "load_config", lambda: config)
    monkeypatch.delenv("AGENT_ORCH_INTERNAL_LEADER_STREAM_ID", raising=False)
    monkeypatch.delenv("AGENT_ORCH_STREAM_TOKEN_FILE", raising=False)
    monkeypatch.delenv("AGENT_ORCH_STREAM_TOKEN", raising=False)
    if identity == "seat":
        monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "node-a:lead")
        monkeypatch.setenv("AGENT_ORCH_STREAM_TOKEN", "seat-fixture")

    assert cli.main(["model-routing", "get"]) == 0
    hello, request = [frame for frame in map(json.loads, socket.raw) if frame["type"] != "pong"]
    assert hello["type"] == "hello"
    assert request["type"] == "model_routing" and request["action"] == "get"
    assert request["request_id"] == json.loads(capsys.readouterr().out)["request_id"]
    if identity == "seat":
        assert "token" not in hello
        assert all(frame["from_stream_id"] == "node-a:lead" and frame["stream_token"] == "seat-fixture"
                   for frame in (hello, request))
        return
    if envelope:
        assert hello["auth_v2"]["proof"] and "token" not in hello
        assert not any(ENVELOPE in frame for frame in socket.raw)
    else:
        assert hello["token"] == "operator-fixture"
    assert "from_stream_id" not in request and "stream_token" not in request


def test_policy_rpc_cannot_fall_back_to_operator_for_a_seat(monkeypatch, tmp_path, capsys):
    from send_boundary_capture import Connection, Socket

    socket = Socket()
    monkeypatch.setattr(wsclient.websockets, "connect", lambda *_args, **_kwargs: Connection(socket))
    monkeypatch.setattr(config_module, "load_config",
                        lambda: Config("ws://unused", "operator-fixture", "node-a", tmp_path))
    monkeypatch.delenv("AGENT_ORCH_INTERNAL_LEADER_STREAM_ID", raising=False)
    monkeypatch.delenv("AGENT_ORCH_STREAM_TOKEN_FILE", raising=False)
    monkeypatch.delenv("AGENT_ORCH_STREAM_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "node-a:lead")
    assert cli.main(["model-routing", "get"]) == 66
    assert socket.raw == []
    assert json.loads(capsys.readouterr().out)["error_code"] == "auth_failed"


def test_legacy_attestation_requires_explicit_evidence(calls):
    assert cli.main(["model-routing", "qa-attest-legacy", *QA_FIELDS, *QA_ORIGIN, "--phase", "qa",
                     "--expected-revision", "1", "--reason", "Verified work", "--evidence-ref", "b"*64]) == 0
    [request] = calls
    assert request["action"] == "qa_attest_legacy" and request["expected_revision"] == 1
    assert request["routing"] == dict(version=1, candidate=CANDIDATE,
                                      producers=[dict(stream_id="node-a:builder", generation="g1")])


def test_work_function_is_separate_from_the_seat_role(calls):
    assert cli.main(["spawn", *WORK, "--work-function", "solver", "--objective", "Check the approach"]) == 0
    [request] = calls
    assert request["role"] == "worker" and request["routing"]["work_function"] == "solver"


def test_typed_artifact_digest_is_distinct_from_git_commit():
    args = cli.build_parser().parse_args([
        "report", "--msg-id", "0", "--status", "done",
        "--result", json.dumps(dict(summary="Examined the synthetic routing fixture", findings=[], no_findings=True, next_action="file")),
        "--qa-verdict", "accept", "--target-sha", "a"*40, "--qa-candidate-identity", "b"*64,
        "--qa-reviewed-scope", "fixture", "--qa-gate-evidence-digest", "c"*64, "--qa-commission-msg-id", "0",
    ])
    payload, _ = cli._report_payload_from_args(args)
    assert payload["target_sha"] == "a"*40
    assert payload["extras"]["qa_review"]["candidate_identity"] == "b"*64


@pytest.mark.parametrize("assignment", [
    {"purpose": "ux_design"}, {"impact": "spec"}, {"impact": "qa"}, {"impact": "change"},
    {"lane_id": "lane-1"}, {"nexus_name": "nexus-1", "unavailable_ref": "receipt-1"},
])
@pytest.mark.parametrize("command", [
    ["spawn", *WORK], ["spawn", *WORK, "--delay", "10m"],
    ["spawn", "--handoff", *WORK], ADD + ["--complexity", "medium"],
    ["schedule", "recurring", "set", "rule-1", "--complexity", "medium"],
    ["send", "node-b:qa", "7", "Review.", "--complexity", "medium", *QA_FIELDS, *QA_ORIGIN],
])
def test_assignment_on_all_routed_requests_and_previews(calls, assignment, command):
    flags = ["--routing-assignment", json.dumps(assignment)]
    assert cli.main([*command, *flags]) == 0
    assert calls[-1]["routing"]["assignment"] == assignment
    assert cli.main([*command, *flags, "--dry-run"]) == 0
    assert calls[-1]["cases"][0]["assignment"] == assignment
    if command[0] == "send":
        case = calls[-1]["cases"][0]
        assert (case["surface"], case["cycle"], case["candidate"], case["producers"]) == (
            "routing", 1, CANDIDATE, [{"stream_id": "node-a:builder", "generation": "g1"}])


@pytest.mark.parametrize("raw", [
    "[]", "null", "{}", '{"purpose":"other"}', '{"impact":"critical"}',
    '{"lane_id":" "}', '{"lane_id":1}', '{"nexus_name":"n"}',
    '{"nexus_name":"n","unavailable_ref":" "}',
    '{"purpose":"ux_design","lane_id":"lane"}', '{"lane_id":"a","lane_id":"b"}',
])
def test_invalid_assignment_rejected_before_transport(calls, raw):
    with pytest.raises(SystemExit) as exc:
        cli.main(["spawn", *WORK, "--routing-assignment", raw])
    assert exc.value.code == 2
    assert not calls


def test_assignment_requires_routing(calls):
    assert cli.main(["spawn", "--routing-assignment", '{"lane_id":"a"}']) == 2
    assert not calls


def test_assignment_admin_payloads_and_digests(calls, tmp_path):
    assignment = {"impact": "qa"}
    flags = ["--routing-assignment", json.dumps(assignment)]
    assert cli.main(["model-routing", "preview", "--complexity", "high", *flags]) == 0
    assert calls[-1]["cases"][0]["assignment"] == assignment
    assert cli.main(["model-routing", "approve", "--expected-revision", "5", "--host", "node-b",
                     "--spec-id", SPEC, "--role", "qa", "--phase", "qa", "--provider", "codex",
                     "--model", "model", "--effort", "high", "--stream-id", "node-a:lead",
                     "--generation", "g1", "--authority-ref", "receipt", "--spawn-key", "key",
                     "--reason", "Review", "--expires-at", "1800000000", *flags,
                     "--complexity", "high", "--review-surface", "routing", "--review-cycle", "1",
                     "--review-candidate", CANDIDATE]) == 0
    assert {k: calls[-1][k] for k in ("assignment", "complexity", "surface", "cycle", "candidate")} == {
        "assignment": assignment, "complexity": "high", "surface": "routing", "cycle": 1, "candidate": CANDIDATE}
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"assignment_rules": {}}))
    publish = ["model-routing", "publish", "--expected-revision", "4", "--policy-file", str(policy),
               "--mode", "enforce", "--reason", "Review", "--confirm-policy", "a" * 64]
    assert cli.main(publish) == 2
    assert cli.main([*publish, "--confirm-source", "B" * 64]) == 0
    assert calls[-1]["confirm_source"] == "b" * 64
    assert cli.main(["model-routing", "rollback", "--expected-revision", "5", "--target-revision", "3",
                     "--reason", "Review", "--confirm-policy", "a" * 64, "--confirm-source", "c" * 64]) == 0
    assert calls[-1]["confirm_source"] == "c" * 64


def test_assignment_preview_conflicts_and_source_digest_validation(calls, tmp_path):
    cases = tmp_path / "cases.json"
    cases.write_text("[]")
    assert cli.main(["model-routing", "preview", "--cases-file", str(cases),
                     "--routing-assignment", '{"lane_id":"lane-1"}']) == 2
    assert not calls
    with pytest.raises(SystemExit) as exc:
        cli.main(["model-routing", "rollback", "--expected-revision", "5", "--target-revision", "3",
                  "--reason", "Review", "--confirm-source", "not-a-digest"])
    assert exc.value.code == 2
    assert not calls


def test_named_nexus_spawn_and_scoped_request_preview(calls):
    facts = {"nexus_name": "dedicated", "unavailable_ref": "decision"}
    args = ["spawn", "--role", "nexus", "--complexity", "routine", "--spec-id", SPEC,
            "--routing-assignment", json.dumps(facts), "--request-id", "request"]
    assert cli.main([*args, "--dry-run"]) == 0
    assert calls[-1]["cases"][0]["spawn_key"] == "request"
    args += ["--idempotency-key", "assignment"]
    assert cli.main([*args, "--dry-run"]) == 0
    assert calls[-1]["cases"][0]["spawn_key"] == "assignment"
    assert cli.main(args) == 0
    assert calls[-1]["session_name"] == facts["nexus_name"]
