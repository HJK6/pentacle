"""Old command lines still parse but retired options never reach handlers."""
import argparse

import pytest

from agent_orch import cli


def test_retired_options_keep_their_arity_and_reject_unknown_arguments():
    parser = argparse.ArgumentParser()
    cli.accept_retired_option(parser, "--old", takes_value=True)
    cli.accept_retired_option(parser, "--flag")
    parser.add_argument("--active", action="store_true")
    assert vars(parser.parse_args(["--flag", "--old=value", "--active"])) == {"active": True}
    for invalid in (["--old"], ["--flag=value"], ["--unrelated"]):
        with pytest.raises(SystemExit):
            parser.parse_args(invalid)


@pytest.mark.parametrize("command, option, field, args", [
    ("start", "--workspace old", "workspace", ""),
    ("start", "--force", "force", ""),
    ("start", "--as other", "as_override", ""),
    ("stop", "--workspace old", "workspace", ""),
    ("stop", "--kill-children", "kill_children", ""),
    ("send", "--inline-inbox", "inline_inbox", "host:peer 7 hello"),
    ("await", "--read-outbox", "read_outbox", "--from host:peer"),
    ("list", "--include-children", "include_children", "--timeout 3"),
    ("work-lane set-state", "--confirmation-question-id q1", "confirmation_question_id",
     "wl-1 --to done --reason finished --expected-version 3 --request-id r1 --composite-stream-id home:assistant"),
])
def test_retired_option_is_invisible(command, option, field, args, capsys):
    parser = cli.build_parser()
    prefix = command.split()
    plain = parser.parse_args(prefix + args.split())
    legacy = parser.parse_args(prefix + option.split() + args.split())
    assert field not in vars(plain)
    assert vars(legacy) == vars(plain)
    with pytest.raises(SystemExit) as help_exit:
        parser.parse_args(prefix + ["--help"])
    assert help_exit.value.code == 0
    assert option.split()[0] not in capsys.readouterr().out
