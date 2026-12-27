"""`agent-orch secret run` and `secret list`: the value reaches a command's environment and nowhere else.

The store is in memory and every value is a random canary made at run time.
"""
from __future__ import annotations

import base64
import io
import os
import random
import string
import subprocess
import sys
import threading
import time
import urllib.parse

import pytest

from agent_orch import cli, secret_cli
from agent_orch.secret_cli import Redactor, redaction_forms
from _shared.secret_entry_store import SecretStoreError, SecretStoreUnavailable

MARK = b"[secret]"


def canary(n=24) -> str:
    return "".join(random.SystemRandom().choice(string.ascii_letters + string.digits) for _ in range(n))


class FakeStore:
    def __init__(self, fields=None, entries=None):
        self.fields = fields or {}
        self.entries = entries or []
        self.asked = []

    def get_fields(self, name):
        self.asked.append(name)
        return dict(self.fields.get(name, {}))

    def list_entries(self):
        return list(self.entries)


def _run(store, name, env, argv, stdin_text=None):
    out, err, warn = io.BytesIO(), io.BytesIO(), io.StringIO()
    status = secret_cli.run_secret(name, env, argv, store=store, out=out, err=err, warn=warn)
    return status, out.getvalue(), err.getvalue(), warn.getvalue()


# -- redaction ------------------------------------------------------------------------


def _feed(redactor, data: bytes, cuts) -> bytes:
    out, last = b"", 0
    for cut in [*cuts, len(data)]:
        out += redactor.feed(data[last:cut])
        last = cut
    return out + redactor.flush()


def test_every_form_of_a_value_is_replaced():
    value = "a b/c+d=e" + canary(6)
    forms = redaction_forms([value])
    raw = value.encode()
    assert raw in forms and base64.b64encode(raw) in forms
    assert urllib.parse.quote(value, safe="").encode() in forms
    for form in forms:
        assert _feed(Redactor(forms), b"x" + form + b"y", []) == b"x" + MARK + b"y"


def test_a_two_field_card_also_hides_the_basic_auth_pair_in_either_order():
    first, second = canary(10), canary(12)
    forms = redaction_forms([first, second])
    for pair in (f"{first}:{second}", f"{second}:{first}"):
        assert base64.b64encode(pair.encode()) in forms
        text = b"Authorization: Basic " + base64.b64encode(pair.encode()) + b"\n"
        assert _feed(Redactor(forms), text, []) == b"Authorization: Basic " + MARK + b"\n"


@pytest.mark.parametrize("which", [0, 1, 2, 3])
def test_a_value_split_across_chunks_is_replaced_at_every_cut(which):
    value = "p q/" + canary(10)
    raw = value.encode()
    variant = [raw, base64.b64encode(raw), urllib.parse.quote(value, safe="").encode(),
               b"head-" + raw + b"-tail"][which]
    forms = redaction_forms([value])
    expected = _feed(Redactor(forms), variant, [])
    assert value.encode() not in expected and (MARK in expected)
    for cut in range(1, len(variant)):
        assert _feed(Redactor(forms), variant, [cut]) == expected, cut
    for cut in range(2, len(variant) - 1):
        assert _feed(Redactor(forms), variant, [1, cut]) == expected


def test_one_byte_at_a_time_and_two_values_back_to_back():
    first, second = canary(9), canary(11)
    data = f"[{first}{second}] {first}".encode()
    forms = redaction_forms([first, second])
    one_at_a_time = _feed(Redactor(forms), data, list(range(1, len(data))))
    assert one_at_a_time == _feed(Redactor(forms), data, []) == b"[" + MARK + MARK + b"] " + MARK


def test_text_that_is_not_a_value_passes_through_untouched():
    forms = redaction_forms([canary()])
    data = os.urandom(5000)
    assert _feed(Redactor(forms), data, [1, 77, 1000]) == data


def test_a_prefix_of_a_value_at_the_end_is_held_back_then_released_on_flush():
    value = canary(16)
    redactor = Redactor(redaction_forms([value]))
    data = b"ok " + value[:5].encode()
    assert redactor.feed(data) == b""  # shorter than the longest form: nothing can be released yet
    assert redactor.flush() == data


# -- running --------------------------------------------------------------------------


def test_the_command_sees_the_value_in_its_environment_and_its_echo_is_replaced():
    value = canary()
    store = FakeStore({"cloudflare/api-token": {"token": value}})
    code = "import os,sys;v=os.environ['CF_TOKEN'];print(len(v));print(v);print(v,file=sys.stderr)"
    status, out, err, _ = _run(store, "cloudflare/api-token", {"CF_TOKEN": "token"}, [sys.executable, "-c", code])
    assert status == 0
    assert out == f"{len(value)}\n".encode() + MARK + b"\n"
    assert err == MARK + b"\n"
    assert value.encode() not in out + err
    assert "CF_TOKEN" not in os.environ


def test_the_value_is_not_in_the_commands_arguments_as_another_process_lists_them():
    value = canary()
    store = FakeStore({"n": {"v": value}})
    seen = {}

    def go():
        seen["result"] = _run(store, "n", {"SECRET_V": "v"}, ["sleep", "3"])

    thread = threading.Thread(target=go)
    thread.start()
    time.sleep(0.8)
    listing = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True).stdout
    thread.join()
    assert "sleep 3" in listing and value not in listing


def test_base64_and_url_encoded_echoes_come_back_replaced_on_both_streams_even_when_split():
    value = "x y/" + canary(14)
    store = FakeStore({"n": {"v": value}})
    code = (
        "import os,sys,time,base64,urllib.parse as u\n"
        "v=os.environ['S']\n"
        "b=base64.b64encode(v.encode()).decode(); q=u.quote(v,safe='')\n"
        "for s in (sys.stdout, sys.stderr):\n"
        "    s.write('b64='+b[:7]); s.flush(); time.sleep(0.15); s.write(b[7:]+'\\n'); s.flush()\n"
        "    s.write('url='+q[:5]); s.flush(); time.sleep(0.15); s.write(q[5:]+'\\n'); s.flush()\n"
        "    s.write('raw='+v[:9]); s.flush(); time.sleep(0.15); s.write(v[9:]+'\\n'); s.flush()\n"
    )
    status, out, err, _ = _run(store, "n", {"S": "v"}, [sys.executable, "-c", code])
    assert status == 0
    for stream in (out, err):
        assert stream == b"b64=[secret]\nurl=[secret]\nraw=[secret]\n"


def test_a_two_field_card_replaces_the_base64_of_first_colon_second():
    user, password = canary(8), canary(12)
    store = FakeStore({"portal/bids": {"user": user, "password": password}})
    pair = base64.b64encode(f"{user}:{password}".encode()).decode()
    code = f"print({pair!r})"
    status, out, _, _ = _run(store, "portal/bids", {"PW": "password"}, [sys.executable, "-c", code])
    assert (status, out) == (0, MARK + b"\n")


def test_the_exit_status_is_passed_through_and_a_missing_command_is_127():
    store = FakeStore({"n": {"v": "abcdefgh123"}})
    assert _run(store, "n", {"S": "v"}, ["sh", "-c", "exit 7"])[0] == 7
    assert _run(store, "n", {"S": "v"}, ["sh", "-c", "kill -TERM $$"])[0] == 128 + 15
    status, out, err, warn = _run(store, "n", {"S": "v"}, ["no-such-command-xyz"])
    assert status == 127 and "no-such-command-xyz" in warn


def test_the_command_gets_no_terminal_and_its_own_session():
    store = FakeStore({"n": {"v": "abcdefgh123"}})
    code = "import os;print(os.isatty(0),os.isatty(1),os.isatty(2),os.getsid(0)==os.getpid())"
    status, out, _, _ = _run(store, "n", {"S": "v"}, [sys.executable, "-c", code])
    assert out == b"False False False True\n"


def test_a_value_under_eight_characters_draws_one_warning_and_is_still_replaced():
    store = FakeStore({"n": {"pin": "4921", "key": "longer-than-eight"}})
    status, out, _, warn = _run(store, "n", {"P": "pin"}, ["sh", "-c", "echo $P; echo $P"])
    assert out == MARK + b"\n" + MARK + b"\n"
    assert warn.count("cannot be hidden reliably") == 1
    assert "4921" not in warn
    _, _, _, quiet = _run(store, "n", {"K": "key"}, ["true"])
    assert quiet == ""


def test_an_unknown_name_or_field_runs_nothing_and_says_so_without_a_value():
    store = FakeStore({"n": {"v": "abcdefgh123"}})
    marker = "ran"
    for name, env in (("missing", {"S": "v"}), ("n", {"S": "nope"})):
        status, out, err, warn = _run(store, name, env, ["sh", "-c", f"echo {marker}"])
        assert status == 2 and marker.encode() not in out and "abcdefgh123" not in warn


def test_bad_variable_names_are_refused():
    store = FakeStore({"n": {"v": "abcdefgh123"}})
    for var in ("1X", "A-B", "", "A B"):
        assert _run(store, "n", {var: "v"}, ["true"])[0] == 2


# -- the command line -----------------------------------------------------------------


def test_the_parser_takes_env_pairs_and_the_command_after_two_dashes():
    args = cli.build_parser().parse_args(
        ["secret", "run", "cloudflare/api-token", "--env", "CF=token", "--env", "X=y", "--", "curl", "-s", "-H", "x"])
    assert args.secret_command == "run" and args.name == "cloudflare/api-token"
    assert secret_cli.split_run_arguments(args) == (["CF=token", "X=y"], ["curl", "-s", "-H", "x"])
    args = cli.build_parser().parse_args(["secret", "run", "--env", "A=b", "n", "--", "true"])
    assert secret_cli.split_run_arguments(args) == (["A=b"], ["true"])


def test_there_is_no_verb_that_prints_a_value(capsys):
    parser = cli.build_parser()
    for verb in ("get", "print", "cat"):
        with pytest.raises(SystemExit):
            parser.parse_args(["secret", verb, "n"])
    # `show` only asks for a card on the operator's phone; it never opens the store (test_secret_show.py).
    assert parser.parse_args(["secret", "show", "n"]).func is cli.secret_show_command
    capsys.readouterr()


def test_run_without_env_or_command_is_a_usage_error(monkeypatch, capsys):
    monkeypatch.setattr(secret_cli, "default_store", lambda: FakeStore({"n": {"v": "abcdefgh123"}}))
    args = cli.build_parser().parse_args(["secret", "run", "n", "--", "true"])
    assert cli.secret_run_command(args) == 2
    args = cli.build_parser().parse_args(["secret", "run", "n", "--env", "S=v"])
    assert cli.secret_run_command(args) == 2


def test_the_store_failing_names_no_error_text(monkeypatch, capsys):
    class Broken:
        def get_fields(self, name):
            raise RuntimeError("AWS: value zzz-secret-text rejected")

    monkeypatch.setattr(secret_cli, "default_store", lambda: Broken())
    args = cli.build_parser().parse_args(["secret", "run", "n", "--env", "S=v", "--", "true"])
    assert cli.secret_run_command(args) == 1
    captured = capsys.readouterr()
    assert "zzz-secret-text" not in captured.out + captured.err


def test_list_shows_names_fields_and_time_saved_and_asks_for_no_value(monkeypatch, capsys):
    value = canary()
    store = FakeStore(fields={"a": {"t": value}}, entries=[
        {"name": "cloudflare/api-token", "fields": ["token"], "saved_at": "2026-12-15T04:00:00Z"},
        {"name": "portal/bids", "fields": ["password", "user"], "saved_at": "2026-12-15T05:00:00Z"}])
    monkeypatch.setattr(secret_cli, "default_store", lambda: store)
    assert cli.secret_list_command(cli.build_parser().parse_args(["secret", "list"])) == 0
    out = capsys.readouterr().out
    assert "cloudflare/api-token" in out and "token" in out and "2026-12-15T04:00:00Z" in out
    assert "portal/bids" in out and "password" in out and "user" in out
    assert value not in out and store.asked == []


# -- repair 1: M7 (the name is checked before any store call) -------------------------------------------


@pytest.mark.parametrize("name", ["../x", "../../etc/passwd", "A", "a//b", "a/b/c/d/e", "", "a/", "/a", "a b",
                                  "a/../b", "a_b", "-a", "a\nb", "x" * 41])
def test_a_bad_name_is_refused_before_the_store_is_asked(name):
    store = FakeStore({name: {"v": "abcdefgh123"}})
    status, out, err, warn = _run(store, name, {"S": "v"}, ["sh", "-c", "echo ran"])
    assert status == 2 and store.asked == [] and out == b""
    assert "secret name" in warn and "abcdefgh123" not in warn


@pytest.mark.parametrize("name", ["cloudflare/api-token", "a", "a/b/c/d", "0day/key-2"])
def test_a_name_the_card_rule_allows_is_looked_up(name):
    store = FakeStore({name: {"v": "abcdefgh123"}})
    assert _run(store, name, {"S": "v"}, ["true"])[0] == 0 and store.asked == [name]


class _RaisingStore:
    def __init__(self, exc):
        self._exc = exc

    def get_fields(self, name):
        raise self._exc

    def list_entries(self):
        raise self._exc


def test_secret_run_names_a_missing_dependency():
    # A store that cannot load boto3 makes run say the dependency is missing, not "could not be read".
    store = _RaisingStore(SecretStoreUnavailable(
        "the secret store needs the boto3 package, which is not installed in this runtime"))
    status, out, err, warn = _run(store, "cloudflare/api-token", {"V": "token"}, ["true"])
    assert status == 1 and out == b""
    assert "boto3" in warn and "could not be read" not in warn


def test_secret_run_other_store_errors_stay_generic_and_value_free():
    # Any other store failure keeps the fixed generic message and never echoes the error text.
    store = _RaisingStore(SecretStoreError("boom-abcdefgh123"))
    status, out, err, warn = _run(store, "cloudflare/api-token", {"V": "token"}, ["true"])
    assert status == 1
    assert warn.strip() == "agent-orch secret run: the secret store could not be read"
    assert "boom-abcdefgh123" not in warn


def test_secret_list_names_a_missing_dependency(monkeypatch, capsys):
    monkeypatch.setattr(secret_cli, "default_store", lambda: _RaisingStore(SecretStoreUnavailable(
        "the secret store needs the boto3 package, which is not installed in this runtime")))
    status = secret_cli.list_command(object())
    captured = capsys.readouterr()
    assert status == 1
    assert "boto3" in captured.err and "could not be read" not in captured.err
