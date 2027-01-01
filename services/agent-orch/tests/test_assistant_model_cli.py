"""`agent-orch assistant model` shows the model, or orders a change and waits for its outcome."""
import argparse

import pytest

from agent_orch import assistant_model_cli, cli

FIRST = dict(provider="codex", model="gpt-6.3-astra", effort="medium")
SECOND = dict(provider="claude", model="claude-opus-5-6", effort="high")
WANTED = "claude/claude-opus-5-6/high"


def reply(shown, change=None, **extra):
    return dict(type="assistant.model.ok", change=change, **shown, **extra)


def change(state, **extra):
    return dict(state=state, target=SECOND, **extra)


def run(choice, *replies):
    asked, replies = [], list(replies)

    async def assistant_once(config, payload, *, timeout):
        asked.append(payload)
        return replies.pop(0)

    code = assistant_model_cli.run(argparse.Namespace(choice=choice, timeout=30.0), load_config=lambda: None,
                                   assistant_once=assistant_once, sleep=lambda _: None)
    assert not replies
    return code, asked


def test_without_a_name_it_shows_the_present_model(capsys):
    assert run(None, reply(FIRST)) == (0, [{"type": "assistant.model"}])
    assert capsys.readouterr().out == "codex/gpt-6.3-astra/medium\n"


def test_a_change_is_ordered_once_and_followed_to_its_end(capsys):
    code, asked = run(WANTED, reply(FIRST, change("waiting")), reply(FIRST, change("starting")), reply(FIRST, change("starting")),
                      reply(SECOND, change("complete", instructions=True)))
    assert code == 0 and [payload.get("choice") for payload in asked] == [WANTED, None, None, None]
    shown = capsys.readouterr()
    assert shown.out == f"The assistant now runs {WANTED}.\n" and shown.err.count("Starting") == 1


@pytest.mark.parametrize("error,words", [
    ("claude_sign_in_required", "Check that claude starts and is signed in"), ("assistant_model_busy", "still working"),
    ("assistant_model_failed", "Its log has the reason")])
def test_a_change_that_failed_says_why_and_that_nothing_changed(capsys, error, words):
    code, _ = run(WANTED, reply(FIRST, change("waiting")), reply(FIRST, change("failed", error=error)))
    shown = capsys.readouterr().err
    assert code == 1 and words in shown and shown.endswith("Nothing was changed.\n")


def test_service_transition_refuses_the_order_without_retrying(capsys):
    code, asked = run(WANTED, dict(type="assistant.model.error", error_code="assistant_model_unconfirmed",
                                   phase="not_started"))
    shown = capsys.readouterr()
    assert code == 1 and asked == [{"type": "assistant.model", "choice": WANTED}]
    assert not shown.out and shown.err == "The service is starting or stopping. Try again later.\n"


def test_a_refusal_without_the_phase_still_reports_uncertainty(capsys):
    code, _ = run(WANTED, dict(type="assistant.model.error", error_code="assistant_model_unconfirmed"))
    assert code == 1 and "not confirmed" in capsys.readouterr().err


def test_an_unconfirmed_start_never_claims_that_nothing_changed(capsys):
    code, _ = run(WANTED, reply(FIRST, change("failed", error="assistant_model_unconfirmed")))
    shown = capsys.readouterr().err
    assert code == 1 and "not confirmed" in shown and "Nothing was changed" not in shown


@pytest.mark.parametrize("code", sorted(assistant_model_cli.REFUSALS))
def test_a_refusal_is_explained(capsys, code):
    result, _ = run(WANTED, dict(type="assistant.model.error", error_code=code))
    assert result == 1 and capsys.readouterr().err == f"{assistant_model_cli.REFUSALS[code]} Nothing was changed.\n"


def test_the_present_model_needs_no_change(capsys):
    assert run(WANTED, reply(SECOND))[0] == 0
    assert capsys.readouterr().out == f"The assistant already runs {WANTED}.\n"


def test_the_assistant_itself_ends_its_turn_instead_of_waiting(capsys):
    code, asked = run(WANTED, reply(FIRST, change("waiting"), own=True))
    assert code == 0 and len(asked) == 1 and "when this turn ends" in capsys.readouterr().out


def test_what_the_new_assistant_lacks_is_said(capsys):
    run(WANTED, reply(FIRST, change("waiting")), reply(SECOND, change("complete", instructions=False, left_open="local:old")))
    shown = capsys.readouterr().err
    assert "without setup instructions" in shown and "local:old could not be closed" in shown


def test_the_command_is_wired():
    args = cli.build_parser().parse_args(["assistant", "model", WANTED])
    assert args.func is cli.assistant_model and args.choice == WANTED
    assert cli.build_parser().parse_args(["assistant", "model"]).choice is None


def test_same_model_start_failure_is_not_success(capsys):
    code, _ = run(WANTED, reply(SECOND, change("starting")), reply(SECOND, change("failed", error="assistant_model_failed")))
    shown = capsys.readouterr()
    assert code == 1 and not shown.out and "Nothing was changed" in shown.err


@pytest.mark.parametrize("parts", [WANTED.split("/"), ["claude", "oops"], ["claude", "opus/high", "medium"]])
def test_model_arguments_use_one_choice(parts):
    args = cli.build_parser().parse_args(["assistant", "model", *parts])
    calls = []

    async def send(config, payload, *, timeout):
        calls.append(payload)
        return reply(SECOND)

    code = assistant_model_cli.run(args, load_config=lambda: None, assistant_once=send)
    if parts == WANTED.split("/"):
        assert code == 0 and calls == [{"type": "assistant.model", "choice": WANTED}]
    else:
        assert code == 1 and not calls
