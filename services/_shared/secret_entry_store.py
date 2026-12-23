"""Where a secret entered on a card is kept: AWS SSM Parameter Store, as SecureString.

One prefix holds every entered secret, `<prefix><name>/<field id>`. The daemon writes
with `SsmSecretStore.put` (and, to undo a part-written save, `get_fields` and `delete`); `agent-orch secret run` and `secret list` read with the same
class. An error from here is always `SecretStoreError` with a fixed message and no chained
cause: the AWS library's own errors can quote the value being written.
"""

from __future__ import annotations

import logging
import os
import posixpath
from typing import Any

DEFAULT_PREFIX = "/pentacle/entered/"
PREFIX_ENV = "PENTACLE_ENTERED_SECRETS_PREFIX"
DEFAULT_REGION = "us-east-1"
_LIBRARY_LOGGERS = ("botocore", "boto3", "urllib3")


class SecretStoreError(Exception):
    """A store call failed. The message is fixed; no value, path or library text is in it."""


class SecretStoreUnavailable(SecretStoreError):
    """The store cannot be reached because a package it needs is not installed in this runtime.

    A SecretStoreError, so callers that only catch the base type keep working, but a distinct
    type and message so `agent-orch secret list/run` can say the dependency is missing rather
    than report the generic "could not be read".
    """


def pin_library_loggers() -> None:
    """Keep the AWS libraries at WARNING or above: at DEBUG they log the request body."""
    for name in _LIBRARY_LOGGERS:
        logger = logging.getLogger(name)
        if logger.level < logging.WARNING:
            logger.setLevel(logging.WARNING)


pin_library_loggers()


def entered_prefix(environ: dict[str, str] | None = None) -> str:
    """The prefix kept for entered secrets, from configuration, always `/…/`."""
    raw = ((environ if environ is not None else os.environ).get(PREFIX_ENV) or DEFAULT_PREFIX).strip()
    return "/" + raw.strip("/") + "/"


def name_prefix(name: str, prefix: str | None = None) -> str:
    return f"{prefix or entered_prefix()}{name}/"


def parameter_path(name: str, field_id: str, prefix: str | None = None) -> str:
    return f"{name_prefix(name, prefix)}{field_id}"


def is_entered_name(parameter: str, prefix: str | None = None) -> bool:
    """Whether a store name falls under the entered-secrets prefix (for the `creds get` guard)."""
    base = (prefix or entered_prefix()).rstrip("/")
    path = posixpath.normpath("/" + str(parameter).strip().lstrip("/"))
    return path == base or path.startswith(base + "/")


def _iso(moment: Any) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(moment, "strftime") else ""


class SsmSecretStore:
    """The entered-secrets store over a boto3 SSM client (injected in tests)."""

    def __init__(self, client: Any = None, *, prefix: str | None = None) -> None:
        self._client = client
        self.prefix = prefix or entered_prefix()

    @property
    def client(self) -> Any:
        if self._client is None:
            missing = False
            try:
                import boto3
            except ImportError:
                missing = True
            if missing:
                # Raised outside the handler so no cause or context carries the import error;
                # a distinct message lets the CLI name the missing dependency.
                raise SecretStoreUnavailable(
                    "the secret store needs the boto3 package, which is not installed in this runtime"
                )
            pin_library_loggers()
            self._client = boto3.client("ssm", region_name=os.environ.get("AWS_REGION") or DEFAULT_REGION)
        return self._client

    def read_parameter(self, parameter: str) -> str:
        """One SecureString by its full name (`name` or `name:version`), decrypted, outside the prefix."""
        pin_library_loggers()
        value = None
        try:
            value = self.client.get_parameter(Name=parameter, WithDecryption=True)["Parameter"]["Value"]
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit, SecretStoreError)):
                raise
        if not isinstance(value, str) or not value:
            raise SecretStoreError("the secret store could not be read")
        return value

    def write_parameter(self, parameter: str, value: str) -> int:
        """Store one SecureString by its full name as a new version; returns the version number."""
        pin_library_loggers()
        version = None
        try:
            version = self.client.put_parameter(Name=parameter, Value=value, Type="SecureString",
                                                Overwrite=True)["Version"]
        except BaseException as exc:  # noqa: BLE001 - the library's text may hold the value
            if isinstance(exc, (KeyboardInterrupt, SystemExit, SecretStoreError)):
                raise
        if type(version) is not int:
            raise SecretStoreError("the secret store refused the write")
        return version

    def put(self, name: str, field_id: str, value: str) -> None:
        """Write one field, replacing any earlier value. No description and no tags are sent."""
        pin_library_loggers()
        failed = False
        try:
            self.client.put_parameter(Name=parameter_path(name, field_id, self.prefix), Value=value,
                                      Type="SecureString", Overwrite=True)
        except BaseException as exc:  # noqa: BLE001 - the library's text may hold the value
            # A SecretStoreError (e.g. the dependency is missing) already carries a safe, fixed
            # message; let it through rather than masking it as the generic write failure.
            if isinstance(exc, (KeyboardInterrupt, SystemExit, SecretStoreError)):
                raise
            failed = True
        if failed:
            # Raised outside the handler so no traceback carries the original error.
            raise SecretStoreError("the secret store refused the write")

    def delete(self, name: str, field_id: str) -> None:
        """Remove one field. A field that is not there is not an error."""
        failed = False
        try:
            self.client.delete_parameter(Name=parameter_path(name, field_id, self.prefix))
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit, SecretStoreError)):
                raise
            code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
            failed = "ParameterNotFound" not in (type(exc).__name__, code)
        if failed:
            raise SecretStoreError("the secret store refused the delete")

    def _by_path(self, path: str, *, decrypt: bool) -> list[dict]:
        found: list[dict] = []
        token = None
        failed = False
        try:
            while True:
                kwargs: dict[str, Any] = {"Path": path, "Recursive": not decrypt, "WithDecryption": decrypt}
                if token:
                    kwargs["NextToken"] = token
                reply = self.client.get_parameters_by_path(**kwargs)
                found.extend(reply.get("Parameters") or [])
                token = reply.get("NextToken")
                if not token:
                    break
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit, SecretStoreError)):
                raise
            failed = True
        if failed:
            raise SecretStoreError("the secret store could not be read")
        return found

    def get_fields(self, name: str) -> dict[str, str]:
        """Every field of one name, decrypted. An unknown name is an empty mapping."""
        path = name_prefix(name, self.prefix)
        return {item["Name"][len(path):]: item["Value"]
                for item in self._by_path(path, decrypt=True)
                if item["Name"].startswith(path) and "/" not in item["Name"][len(path):]}

    def list_entries(self) -> list[dict]:
        """Names, field ids and the time saved. Values are never requested."""
        grouped: dict[str, dict] = {}
        for item in self._by_path(self.prefix, decrypt=False):
            rest = item["Name"][len(self.prefix):] if item["Name"].startswith(self.prefix) else ""
            name, _, field_id = rest.rpartition("/")
            if not name or not field_id:
                continue
            entry = grouped.setdefault(name, {"name": name, "fields": [], "saved_at": ""})
            entry["fields"].append(field_id)
            entry["saved_at"] = max(entry["saved_at"], _iso(item.get("LastModifiedDate")))
        for entry in grouped.values():
            entry["fields"].sort()
        return [grouped[name] for name in sorted(grouped)]
