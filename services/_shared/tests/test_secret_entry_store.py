"""The store behind entered secrets: paths, the SSM calls, and errors that never carry a value."""

from __future__ import annotations

import datetime
import logging
import random
import string
import sys
import traceback

import pytest

from _shared import secret_entry_store as store_mod
from _shared.secret_entry_store import (
    DEFAULT_PREFIX,
    SecretStoreError,
    SecretStoreUnavailable,
    SsmSecretStore,
    entered_prefix,
    is_entered_name,
    parameter_path,
)


def _canary() -> str:
    return "".join(random.SystemRandom().choice(string.ascii_letters + string.digits) for _ in range(24))


class ParameterNotFound(Exception):
    """Named as boto3's modeled SSM error is, which is how the store recognises it."""


class FakeSsm:
    """The slice of boto3's SSM client the store uses, in memory."""

    def __init__(self, fail_with=None):
        self.params: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self.fail_with = fail_with

    def put_parameter(self, **kwargs):
        self.calls.append(("put_parameter", kwargs))
        if self.fail_with is not None:
            raise self.fail_with(kwargs["Value"])
        self.params[kwargs["Name"]] = {"Value": kwargs["Value"], "Type": kwargs["Type"],
                                       "LastModifiedDate": datetime.datetime(2026, 12, 15, 4, 0, tzinfo=datetime.timezone.utc)}
        return {"Version": 1}

    def delete_parameter(self, **kwargs):
        self.calls.append(("delete_parameter", kwargs))
        if self.fail_with is not None:
            raise self.fail_with(kwargs["Name"])
        if kwargs["Name"] not in self.params:
            raise ParameterNotFound(kwargs["Name"])
        del self.params[kwargs["Name"]]
        return {}

    def get_parameters_by_path(self, **kwargs):
        self.calls.append(("get_parameters_by_path", kwargs))
        path = kwargs["Path"]
        found = [{"Name": n, "Value": p["Value"] if kwargs.get("WithDecryption") else "ciphertext",
                  "LastModifiedDate": p["LastModifiedDate"]}
                 for n, p in sorted(self.params.items()) if n.startswith(path)
                 and (kwargs.get("Recursive") or "/" not in n[len(path):])]
        return {"Parameters": found}


def test_the_default_prefix_and_its_setting(monkeypatch):
    monkeypatch.delenv("PENTACLE_ENTERED_SECRETS_PREFIX", raising=False)
    assert DEFAULT_PREFIX == "/pentacle/entered/"
    assert entered_prefix() == "/pentacle/entered/"
    monkeypatch.setenv("PENTACLE_ENTERED_SECRETS_PREFIX", "pentacle/test-entered")
    assert entered_prefix() == "/pentacle/test-entered/"


def test_the_parameter_path_is_prefix_name_and_field():
    assert parameter_path("cloudflare/api-token", "token", prefix="/pentacle/entered/") == \
        "/pentacle/entered/cloudflare/api-token/token"


def test_an_entered_name_is_anything_under_the_prefix():
    assert is_entered_name("/pentacle/entered/x/y", prefix="/pentacle/entered/")
    assert is_entered_name("pentacle/entered/x/y", prefix="/pentacle/entered/")
    assert is_entered_name("/pentacle/entered", prefix="/pentacle/entered/")
    assert not is_entered_name("/neutral/creds/x", prefix="/pentacle/entered/")
    assert not is_entered_name("/pentacle/entered-other/x", prefix="/pentacle/entered/")
    assert is_entered_name("/pentacle/x/../entered/y", prefix="/pentacle/entered/")
    assert not is_entered_name("/pentacle/entered/../creds/x", prefix="/pentacle/entered/")


def test_put_writes_a_secure_string_with_no_description_or_tags():
    client = FakeSsm()
    value = _canary()
    SsmSecretStore(client, prefix="/p/").put("a/b", "token", value)
    (verb, kwargs), = client.calls
    assert verb == "put_parameter"
    assert kwargs == {"Name": "/p/a/b/token", "Value": value, "Type": "SecureString", "Overwrite": True}


def test_put_again_overwrites():
    client = FakeSsm()
    store = SsmSecretStore(client, prefix="/p/")
    store.put("a", "token", "one-one-one")
    store.put("a", "token", "two-two-two")
    assert client.params["/p/a/token"]["Value"] == "two-two-two"


@pytest.mark.parametrize("make", [
    lambda value: RuntimeError(f"boom {value}"),
    lambda value: ValueError(f"Invalid type for parameter Value, value: {value}, type: <class 'int'>"),
])
def test_a_failed_write_raises_only_the_fixed_error_with_no_chained_value(make):
    value = _canary()
    with pytest.raises(SecretStoreError) as raised:
        SsmSecretStore(FakeSsm(fail_with=make), prefix="/p/").put("a", "token", value)
    text = "".join(traceback.format_exception(raised.value))
    assert value not in text and value not in str(raised.value) and value not in repr(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_botocore_errors_that_quote_the_value_are_not_carried():
    botocore_exceptions = pytest.importorskip("botocore.exceptions")
    value = _canary()

    def client_error(v):
        return botocore_exceptions.ClientError(
            {"Error": {"Code": "ValidationException", "Message": f"Value {v} rejected"}}, "PutParameter")

    def param_error(v):
        return botocore_exceptions.ParamValidationError(report=f"Invalid value {v}")

    for make in (client_error, param_error):
        with pytest.raises(SecretStoreError) as raised:
            SsmSecretStore(FakeSsm(fail_with=make), prefix="/p/").put("a", "token", value)
        text = "".join(traceback.format_exception(raised.value))
        assert value not in text


def test_delete_removes_one_field_and_an_absent_one_is_not_an_error():
    client = FakeSsm()
    store = SsmSecretStore(client, prefix="/p/")
    store.put("a", "user", "someone")
    store.put("a", "token", "example-value-1")
    store.delete("a", "token")
    store.delete("a", "token")
    assert list(client.params) == ["/p/a/user"]
    assert [kwargs for verb, kwargs in client.calls if verb == "delete_parameter"] == [{"Name": "/p/a/token"}] * 2


def test_botocore_parameter_not_found_on_delete_is_not_an_error():
    botocore_exceptions = pytest.importorskip("botocore.exceptions")

    def not_found(name):
        return botocore_exceptions.ClientError({"Error": {"Code": "ParameterNotFound", "Message": "x"}},
                                               "DeleteParameter")
    SsmSecretStore(FakeSsm(fail_with=not_found), prefix="/p/").delete("a", "token")


def test_a_failed_delete_raises_only_the_fixed_error():
    with pytest.raises(SecretStoreError) as raised:
        SsmSecretStore(FakeSsm(fail_with=lambda name: RuntimeError(f"boom {name}")), prefix="/p/").delete("a", "t")
    assert "boom" not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_missing_boto3_is_named_not_reported_as_unreadable(monkeypatch):
    # With no injected client the store imports boto3 lazily; when it is absent, the error names
    # the missing dependency (a SecretStoreUnavailable) instead of the generic "could not be read",
    # and still carries no chained cause.
    monkeypatch.setitem(sys.modules, "boto3", None)  # makes `import boto3` raise ImportError
    for call in (lambda s: s.list_entries(), lambda s: s.get_fields("a"), lambda s: s.put("a", "t", "x")):
        with pytest.raises(SecretStoreError) as raised:
            call(SsmSecretStore(prefix="/p/"))
        assert isinstance(raised.value, SecretStoreUnavailable)
        assert "boto3" in str(raised.value)
        assert "could not be read" not in str(raised.value)
        assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_get_fields_reads_every_field_of_a_name_with_decryption():
    client = FakeSsm()
    store = SsmSecretStore(client, prefix="/p/")
    store.put("portal/bids", "user", "someone")
    store.put("portal/bids", "password", "hunter22hunter")
    store.put("portal/bids/deeper", "x", "not-a-field-of-bids")
    assert store.get_fields("portal/bids") == {"user": "someone", "password": "hunter22hunter"}
    verb, kwargs = client.calls[-1]
    assert (verb, kwargs["Path"], kwargs["WithDecryption"], kwargs["Recursive"]) == (
        "get_parameters_by_path", "/p/portal/bids/", True, False)


def test_get_fields_of_an_unknown_name_is_an_empty_mapping():
    assert SsmSecretStore(FakeSsm(), prefix="/p/").get_fields("nope") == {}


def test_list_entries_groups_fields_by_name_and_never_asks_for_decryption():
    client = FakeSsm()
    store = SsmSecretStore(client, prefix="/p/")
    store.put("cloudflare/api-token", "token", "aaaa-aaaa-aaaa")
    store.put("portal/bids", "user", "someone")
    store.put("portal/bids", "password", "hunter22hunter")
    entries = store.list_entries()
    assert entries == [
        {"name": "cloudflare/api-token", "fields": ["token"], "saved_at": "2026-12-15T04:00:00Z"},
        {"name": "portal/bids", "fields": ["password", "user"], "saved_at": "2026-12-15T04:00:00Z"},
    ]
    verb, kwargs = client.calls[-1]
    assert kwargs["WithDecryption"] is False
    assert "aaaa-aaaa-aaaa" not in repr(entries)


def test_the_loggers_of_the_aws_libraries_are_pinned_to_warning():
    for name in ("botocore", "urllib3"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    store_mod.pin_library_loggers()
    for name in ("botocore", "urllib3", "boto3"):
        assert logging.getLogger(name).level >= logging.WARNING
    logging.getLogger("botocore.endpoint").debug("x")
    assert not logging.getLogger("botocore.endpoint").isEnabledFor(logging.DEBUG)
