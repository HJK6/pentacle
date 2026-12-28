"""Public metadata and reply boundaries for input/secret_view."""
import base64
import json
from pathlib import Path

import pytest

from _shared import secret_view as sv
from _shared.question_card import CardFormatError, validate_question_card


def test_off_by_default():
    assert not sv.switch_on({})
    assert not sv.switch_on({sv.SWITCH_ENV: "disabled"})
    assert sv.switch_on({sv.SWITCH_ENV: "on"})


NAMES = json.loads((Path(__file__).resolve().parents[3] /
                    "pentacle-chat-core/tests/fixtures/secret_view_names_v1.json").read_text())


@pytest.mark.parametrize("name", [None, 1, [], *NAMES["refused"]])
def test_parameter_shape_is_checked_without_normalization(name):
    assert not sv.valid_parameter_path(name)


def test_only_one_exact_name_and_decline():
    for name in NAMES["accepted"]:
        source = {"store": "ssm", "name": name}
        card = {"v": 1, "kind": "input", "subkind": "secret_view", "secret_view": source}
        validate_question_card(card, response_mode="single_choice", options=[sv.DECLINE])
        for bad in ({"store": "other"}, {"reason": "extra"}, {"name": "/bad?"}, {"asker_generation": "g1"}):
            with pytest.raises(CardFormatError):
                validate_question_card({**card, "secret_view": {**source, **bad}},
                                       response_mode="single_choice", options=[sv.DECLINE])
        for mode, options in (("free_text", []), ("single_choice", []), ("single_choice", [{"key": "ack", "label": "OK"}])):
            with pytest.raises(CardFormatError):
                validate_question_card(card, response_mode=mode, options=options)


def test_fixed_width_utf8_and_no_ambiguous_padding():
    for raw in ("a", "a\nb", "é" * 2048, "a" * 4096):
        assert sv.valid_value(raw)
        assert len(base64.b64decode(sv.pad(raw), validate=True)) == 4096
        assert sv.unpad(sv.pad(raw)) == raw
    for bad in (None, b"bytes", "", "\x00", "a\0b", "\ud800", "é" * 2048 + "a"):
        assert not sv.valid_value(bad)


@pytest.mark.parametrize("name", ["/example/demo", "/pentacle/entered/example/key"])
def test_parameter_store_requests_exactly_one_decrypted_value(name):
    from _shared.secret_entry_store import SsmSecretStore
    calls = []

    class Client:
        def get_parameter(self, **args):
            calls.append(args)
            return {"Parameter": {"Value": "synthetic"}}

    assert SsmSecretStore(client=Client()).get_parameter(name) == "synthetic"
    assert calls == [{"Name": name, "WithDecryption": True}]


def test_view_client_has_one_bounded_attempt_without_changing_entry(monkeypatch):
    import sys
    from types import SimpleNamespace
    from _shared.secret_entry_store import SsmSecretStore

    def client(service, **kwargs):
        assert service == "ssm"
        return kwargs

    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "botocore.config", SimpleNamespace(Config=dict))
    assert "config" not in SsmSecretStore().client
    options = SsmSecretStore(for_view=True).client["config"]
    assert options["retries"] == {"total_max_attempts": 1}
    assert options["connect_timeout"] + options["read_timeout"] < 15
