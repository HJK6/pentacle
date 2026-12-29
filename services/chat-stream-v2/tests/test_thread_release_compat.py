"""Public instructions and mixed CLI/daemon versions across the release switches."""
import ast
import asyncio
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import main

from smoke.test_assistant_owed_socket import eventually, operator_send
from test_assistant_dispatch_turn_final import run

SERVICE = Path(__file__).resolve().parents[1]
CLI = SERVICE.parent / "agent-orch"
COMPOSITE = "fixture-host:assistant"
SEAT = "fixture-host:v2-test"


def test_instruction_texts_carry_the_tag_argument(tmp_path):
    async def body(h):
        from test_thread_publish_tags import prepare_ledger
        await prepare_ledger(h)
        await h.store.put("thread.first_reply_enforcement", "off")
        route = await h.route("compat")
        await h.dispatch_user(route, "compat-user")
        await h.ingest("ASSIST_TEXT", "done", "compat-final", final=True)
        notice = await h.store.submit(lambda conn: conn.execute(
            "SELECT body FROM v2_outbound_notices WHERE kind='dispatch_no_reply'").fetchone()[0])
        packet = json.loads(route["route_json"])["direct_envelope"]["wire_body"]
        from thread_tags import tag_argument
        argument = (await h.store.read_feature(tag_argument)).strip()
        assert argument.startswith(
            "--tag <goal:id, lane:id, management, idea, issue, general_question, thread:id or none>")
        assert argument in packet
        assert argument in notice.split("\nFinal: ", 1)[1]
    run(body, strict=True)


@pytest.mark.parametrize("composite", [COMPOSITE, "fixture-host:second"], ids=["primary", "second"])
def test_a_lane_dispatch_carries_the_tag_argument_of_the_primary(composite):
    """The function of the running service, without starting one. A second assistant files no tags."""
    tree = ast.parse((SERVICE / "main.py").read_text())
    names = {name: getattr(main, name) for name in ("json", "voice_answers_dispatch_block", "voice_context_dispatch_block",
                                                    "voice_context_from_route")}
    sent = []

    class Comms:
        async def send_assistant_backend(self, message):
            sent.append(message)
            return {"delivery": "landed"}

    class Rows:
        no_reply_final_suffix = " --tag <lane:id or none> (none requires --none-reason)"

        async def get_voice_answer_binding_for_input(self, **_kwargs):
            return None

        def summary_block_for_route(self, _route):
            return ""
    names |= {"store": Rows(), "comms": Comms(), "primary_stream": COMPOSITE}
    function = next(node for node in ast.walk(tree) if getattr(node, "name", "") == "_dispatch_assistant_route")
    exec(compile(ast.Module([function], []), "main.py", "exec"), names)
    asyncio.run(names["_dispatch_assistant_route"]({
        "stream_id": composite, "route_target": SEAT, "dispatch_id": "d1", "input_identity": "m1", "body": "Please check",
        "routing_state": "resolved", "route_json": json.dumps({"disposition": "lane", "lane_id": "wl-1"})}))
    [command] = [line for line in sent[0]["text"].splitlines() if line.startswith("Publish visible prose only with: ")]
    assert command.endswith("--publish-kind prose --message <text>"
                            + (Rows.no_reply_final_suffix if composite == COMPOSITE else ""))


@contextmanager
def daemon(root):
    restarting = (root / "sessions.db").exists()
    (root / "ready.json").unlink(missing_ok=True)
    env = {key: val for key, val in os.environ.items() if not key.startswith(("PENTACLE_", "AGENT_ORCH_"))
           and key not in {"TMUX", "TMUX_PANE"}}
    env.update(PENTACLE_HOST_ID="fixture-host", XDG_CONFIG_HOME=str(root / "config"),
               XDG_STATE_HOME=str(root / "state"), XDG_DATA_HOME=str(root / "data"),
               PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=os.pathsep.join(map(str, (SERVICE, SERVICE.parent, CLI))))
    with (root / "daemon.log").open("a") as log:
        child = subprocess.Popen([sys.executable, str(SERVICE / "tests/helpers/owed_process.py"), str(root), "--ledger"],
                                 env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            def ready():
                assert child.poll() is None, (root / "daemon.log").read_text()
                path = root / "ready.json"
                return json.loads(path.read_text()) if path.exists() else None
            state = eventually(ready)
            env.update(AGENT_ORCH_WS_URL=f"ws://127.0.0.1:{state['port']}", AGENT_ORCH_STREAM_ID=SEAT,
                       AGENT_ORCH_STREAM_TOKEN=state["token"], AGENT_ORCH_RUNTIME_DIR=str(root / "cli-runtime"))

            def cli(*args, expected=0, operator=False):
                call_env = env | {"AGENT_ORCH_TOKEN": ""}
                if operator:
                    call_env = {**call_env, "AGENT_ORCH_TOKEN": state["credential"]}
                    del call_env["AGENT_ORCH_STREAM_ID"], call_env["AGENT_ORCH_STREAM_TOKEN"]
                proc = subprocess.run([sys.executable, "-m", "agent_orch.cli", *args],
                                      env=call_env, capture_output=True, text=True, timeout=15)
                assert proc.returncode == expected, proc.stdout + proc.stderr
                return json.loads(proc.stdout.splitlines()[-1])
            # Exercise the previous CLI contract, including reloading its saved choice.
            if not restarting:
                cli("thread-ledger", "setting", "set", "thread.first_reply_enforcement", "off", "--json")
            yield state, cli
        finally:
            child.terminate()
            child.wait(timeout=15)
            assert child.returncode == 0, (root / "daemon.log").read_text()


def wait_for_packet(root, input_id):
    def packet():
        path = root / "pastes.json"
        if path.exists():
            return next((row for row in json.loads(path.read_text())
                         if f"reply_to_message_id: {input_id}\n" in row), None)
        return None
    return eventually(packet)


def publish_args(dispatch, identity, body):
    return ["assistant", "publish", "--request-id", "publish:" + dispatch, "--composite-stream-id", COMPOSITE,
            "--dispatch-id", dispatch, "--reply-to-message-id", identity, "--publish-kind", "prose",
            "--response-state", "final", "--message", body, "--owes", "none"]


def test_socket_publish_read_rebuild_and_switches_across_restart(tmp_path):
    def dispatch(state, identity):
        assert asyncio.run(operator_send(state["port"], state["credential"], identity))["type"] == "send.result"
        wire = wait_for_packet(tmp_path, identity)
        return wire, wire.split("dispatch_id: ", 1)[1].splitlines()[0]

    with daemon(tmp_path) as (state, cli):
        # Exercise the original tag-only protocol, including the missing-tag refusal.
        cli("thread-ledger", "setting", "set", "thread.first_reply_enforcement", "off", "--json")
        wire, second = dispatch(state, "tagged")
        assert "--tag" in wire
        args = publish_args(second, "tagged", "Tagged final")
        assert cli(*args, expected=1)["error_code"] == "assistant_publish_tags_required"
        assert cli(*args, "--tag", "goal:epic_example")["tags"] == ["goal:epic_example"]
        target = ["thread-ledger", "timeline", "--goal", "epic_example", "--json"]
        rows = cli(*target)["entries"]
        assert {row["subject_id"] for row in rows} == {"publish:" + second, "tagged"}
        assert len(cli(*target, operator=True)["entries"]) == 2
        assert cli("thread-ledger", "rebuild", "--json")["counts"] == {"publication": 1, "operator_message": 1}
        assert [row["pointer"] for row in cli(*target)["entries"]] == [row["pointer"] for row in rows]
    with daemon(tmp_path) as (restarted, cli):
        first_wire, first_after_restart = dispatch(restarted, "first-after-restart")
        assert "--tag" in first_wire
        cli(*publish_args(first_after_restart, "first-after-restart", "After restart"),
            "--tag", "none", "--none-reason", "No work lane applies")
        for setting in ("thread.tags.required", "thread.filing.enabled"):
            assert cli("thread-ledger", "setting", "get", setting, "--json")["value"] == "on"
            refused = cli("thread-ledger", "setting", "set", setting, "off", "--json", expected=1)
            assert refused["error_code"] == "thread_setting_retired"
        assert cli("thread-ledger", "timeline", "--goal", "epic_example", "--json")["paused"] is False


def test_text_publication_new_tags_and_reason_over_real_socket(tmp_path):
    with daemon(tmp_path) as (state, cli):
        cli("thread-ledger", "setting", "set", "thread.tags.required", "on", "--json")
        cli("thread-ledger", "setting", "set", "thread.first_reply_enforcement", "off", "--json")
        for number, targets in enumerate((
            ["management"], ["idea"], ["issue"], ["issue", "goal:epic_example"], ["none"],
        )):
            identity = f"tagged-{number}"
            assert asyncio.run(operator_send(state["port"], state["credential"], identity))["type"] == "send.result"
            wire = wait_for_packet(tmp_path, identity)
            dispatch = wire.split("dispatch_id: ", 1)[1].splitlines()[0]
            args = [arg for tag in targets for arg in ("--tag", tag)]
            if targets == ["none"]:
                args += ["--none-reason", "An intake lane is missing"]
            published = cli(*publish_args(dispatch, identity, "Tagged final"), *args)
            assert published["tags"] == targets
            assert "none_reason" not in published
            subject = "publication:" + published["publication_key"]
            episodes = cli("thread-ledger", "tags", "--subject", subject, "--json")["episodes"]
            assert [row["none_reason"] for row in episodes] == (
                ["An intake lane is missing"] if targets == ["none"] else [None] * len(targets)
            )


@pytest.mark.parametrize("command", ["send-file", "send-image", "send-design-link"])
def test_file_publication_tags_over_real_socket(tmp_path, monkeypatch, capsys, command):
    # A none file publication now carries an explicit reason (enforced regime).
    _assert_file_publication_tags(tmp_path, monkeypatch, capsys, command, ["none"], "No work lane applies")


@pytest.mark.parametrize("command", ["send-file", "send-image", "send-design-link"])
@pytest.mark.parametrize("targets,reason", [
    (["management"], None), (["idea"], None), (["issue"], None),
    (["issue", "lane:wl-example"], None), (["none"], "A documentation lane is missing"),
])
def test_new_file_publication_tags_over_real_socket(tmp_path, monkeypatch, capsys, command, targets, reason):
    _assert_file_publication_tags(tmp_path, monkeypatch, capsys, command, targets, reason)


def _assert_file_publication_tags(tmp_path, monkeypatch, capsys, command, targets, reason):
    import sqlite3

    from agent_orch import cli
    from agent_orch.config import Config
    path = tmp_path / ("synthetic.pdf" if command == "send-file" else "synthetic.png")
    path.write_bytes(b"%PDF synthetic file" if command == "send-file" else b"\x89PNG\r\n\x1a\n" + b"\0" * 24)

    with daemon(tmp_path) as (state, subprocess_cli):
        assert asyncio.run(operator_send(state["port"], state["credential"], "attachment-ref"))["type"] == "send.result"
        wait_for_packet(tmp_path, "attachment-ref")
        subprocess_cli("thread-ledger", "setting", "set", "thread.tags.required", "on", "--json")
        monkeypatch.setattr(cli, "load_config", lambda: Config(f"ws://127.0.0.1:{state['port']}", "", "fixture-host",
                                                              tmp_path / "cli-state"))
        monkeypatch.setattr("agent_orch.send_boundary.stream_token_from_env", lambda: state["token"])
        monkeypatch.setenv("AGENT_ORCH_STREAM_ID", SEAT)
        monkeypatch.setenv("PENTACLE_STREAM_ID", SEAT)
        monkeypatch.setenv("AGENT_ORCH_STREAM_TOKEN", state["token"])
        monkeypatch.delenv("AGENT_ORCH_STREAM_TOKEN_FILE", raising=False)
        monkeypatch.delenv("AGENT_ORCH_INTERNAL_LEADER_STREAM_ID", raising=False)
        monkeypatch.delenv("PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID", raising=False)
        if command == "send-file":
            args = cli.build_parser().parse_args([command, str(path)])
            assert args.func(args) == 0
            upload = json.loads(capsys.readouterr().out)
            assert upload["upload_id"] and "tags" not in upload
            tail = ["--upload-id", upload["upload_id"], "--to", COMPOSITE, "--proactive"]
        elif command == "send-design-link":
            link = {"dashboard": "design", "target": {"project_id": "fixture", "design_id": "board"},
                    "title": "Fixture board", "subtitle": "Fixture board", "revision_id": "a" * 64}
            monkeypatch.setattr(cli, "_resolve_design_preview", lambda *args: (path, sha256(path.read_bytes()).hexdigest(), link))
            tail = ["fixture", "board", "--request-id", "fixture-link"]
        else:
            tail = [str(path)]
        tail += ["--caption", "Stored attachment", "--note-type", "result", "--ref", "message:attachment-ref"]
        args = cli.build_parser().parse_args([command, *tail])
        assert args.func(args) == 1
        rejected = capsys.readouterr()
        assert "assistant_publish_tags_required" in rejected.out + rejected.err
        tag_args = [arg for target in targets for arg in ("--tag", target)]
        if reason is not None:
            tag_args += ["--none-reason", reason]
        args = cli.build_parser().parse_args([command, *tail, *tag_args])
        assert args.func(args) == 0
        output = capsys.readouterr().out
        receipt = json.loads(output)
        assert receipt["tags"] == targets and receipt["tags_unresolved"] is None
        tags = subprocess_cli("thread-ledger", "tags", "--subject",
                              "publication:" + receipt["request_id"], "--json")
        if reason is not None:
            assert tags["episodes"][0]["none_reason"] == reason
            assert reason not in output and "none_reason" not in receipt
            with sqlite3.connect((tmp_path / "sessions.db").as_uri() + "?mode=ro", uri=True) as conn:
                event = conn.execute("SELECT event_json FROM session_event_tail WHERE event_id=?",
                                     (receipt["event_id"],)).fetchone()[0]
            assert reason not in event and "none_reason" not in event


def test_primary_tags_switch_does_not_apply_to_secondary_composite(tmp_path):
    from dataclasses import replace
    from test_assistant_owed import ROOT, reply
    from test_thread_publish_tags import prepare_ledger, require_tags

    async def body(h):
        await prepare_ledger(h)
        h.composite.env_config = replace(h.composite.env_config, name="secondary")
        h.composite.config = h.composite.env_config
        await h.composite.ensure_projection()
        await require_tags(h)
        route = await h.route("secondary-input")
        packet = json.loads(route["route_json"])["direct_envelope"]["wire_body"]
        assert "--tag" not in packet
        await h.dispatch_user(route, "secondary-user")
        await h.ingest("ASSIST_TEXT", "done", "secondary-final", final=True)
        notice = await h.store.submit(lambda conn: conn.execute(
            "SELECT body FROM v2_outbound_notices WHERE kind='dispatch_no_reply'").fetchone()[0])
        assert "--tag" not in notice
        assert "tags" not in await h.composite.publish(reply(h, route), actor_stream_id=ROOT)
        rejected = reply(h, route, tags=["none"])
        with pytest.raises(ValueError, match="assistant_publish_payload_invalid"):
            await h.composite.publish(rejected, actor_stream_id=ROOT)
    run(body, strict=True)


def test_socket_direct_operator_send_is_filed_without_seat_action(tmp_path):
    with daemon(tmp_path) as (state, cli):
        response = asyncio.run(operator_send(state["port"], state["credential"], "direct-input", stream=SEAT))
        assert response["type"] == "send.result"
        rows = eventually(lambda: cli("thread-ledger", "timeline", "--stream", SEAT,
                                      "--kind", "direct_message", "--json")["entries"])
        assert [row["subject_id"] for row in rows] == ["direct-input"]
        assert rows[0]["opening_words"] == "Please return a result"
        episodes = cli("thread-ledger", "tags", "--subject", "direct_message:direct-input", "--json")["episodes"]
        assert [(row["target_kind"], row["set_by"]) for row in episodes] == [("none", "daemon")]
