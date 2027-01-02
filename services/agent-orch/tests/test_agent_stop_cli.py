"""The commands for stopped agents."""
import pytest

from agent_orch import cli


@pytest.fixture
def sent(monkeypatch):
    seen = []

    async def rpc(_config, payload, **_options):
        seen.append(payload)
        return {"type": payload["type"] + ".ok"}
    monkeypatch.setattr(cli, "coordination_once", rpc)
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "fixture:desk")
    return seen


def run(*args):
    parsed = cli.build_parser().parse_args(["agent-stop", *args])
    return parsed.func(parsed)


def test_list_and_lift_name_what_the_desk_decided(sent, capsys):
    assert run("list") == 0
    assert run("lift", "fixture:agent", "--cause", "refusal", "--reason", "Read and clean") == 0
    desk = {"from_stream_id": "fixture:desk"}
    assert sent == [{"type": "agent.stop.list", **desk}, {
        "type": "agent.stop.lift", "stream_id": "fixture:agent", "cause": "refusal", "reason": "Read and clean", **desk}]


def test_report_and_rule_send_what_was_said_and_nothing_else(sent, capsys):
    rule = ("rule", "--incident", "agent-stop-1", "--evidence", "review-1")
    assert run("report", "fixture:agent", "--reason", "Its chat at noon") == 0
    assert run(*rule, "--result", "clean") == 0
    assert run(*rule, "--result", "refused", "--same-work", "no", "--operator", "message-1") == 0
    ruled = {"type": "agent.stop.rule", "incident": "agent-stop-1", "evidence": "review-1", "from_stream_id": "fixture:desk"}
    assert sent == [
        {"type": "agent.stop.report", "stream_id": "fixture:agent", "reason": "Its chat at noon", "from_stream_id": "fixture:desk"},
        {**ruled, "result": "clean"}, {**ruled, "result": "refused", "same_work": "no", "operator": "message-1"}]


@pytest.mark.parametrize("args", [
    ("report", "fixture:agent"), ("rule", "--incident", "agent-stop-1", "--result", "clean"),
    ("rule", "--incident", "agent-stop-1", "--result", "perhaps", "--evidence", "review-1"),
    ("lift", "fixture:agent", "--reason", "why"), ("lift", "fixture:agent", "--cause", "model"),
    ("lift", "fixture:agent", "--cause", "other", "--reason", "why")])
def test_each_command_needs_its_known_words(sent, args):
    with pytest.raises(SystemExit):
        run(*args)
    assert sent == []


@pytest.mark.parametrize("tries, code", [(1, 0), (3, 0), (4, 2)])
def test_a_report_that_was_not_stored_goes_out_again_with_pauses(monkeypatch, capsys, tries, code):
    """The command waits by itself, so no agent repeats it in a tight loop."""
    seen, pauses = [], []

    async def file(_config, request, **_options):
        seen.append(request["report_id"])
        if len(seen) < tries:
            return {"type": "report.error", "error_code": "report_try_again",
                    "error_message": "Nothing is stored. Run the same report command again in one minute."}
        return {"type": "report.ok", "report_id": request["report_id"], "durability_ack": True}
    monkeypatch.setattr(cli, "report_once", file)
    monkeypatch.setattr(cli.time, "sleep", pauses.append)
    monkeypatch.setenv("AGENT_ORCH_STREAM_ID", "fixture:agent")
    args = cli.build_parser().parse_args(["report", "--msg-id", "0", "--status", "progress", "--result", '{"summary":"Half of the work is done now."}'])
    assert args.func(args) == code
    assert len(set(seen)) == 1 and pauses == [5.0, 15.0][:len(seen) - 1] and len(seen) <= 3
    if code:
        assert "Run the same report command again in one minute" in capsys.readouterr().err
