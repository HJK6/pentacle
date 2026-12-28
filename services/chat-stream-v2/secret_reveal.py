"""One direct, authenticated phone reply. No secret ever enters a notification or an audit row."""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
import os
import re
import secrets
import sys
import uuid
import weakref
from pathlib import Path
from typing import Any, Callable

SERVICES_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICES_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICES_ROOT))

from logging_config import pin_websockets_loggers  # noqa: E402
from _shared import secret_view as sv  # noqa: E402
from _shared import secret_view_store  # noqa: E402
from _shared.secret_entry_store import SsmSecretStore, pin_library_loggers  # noqa: E402
from secret_view_ask import deadline_epoch  # noqa: E402
from secret_view_keys import PHONE_CLIENT, usable_key, verify_signature  # noqa: E402

log = logging.getLogger("chat_streamd_v2.secret_reveal")
pin_library_loggers()
pin_websockets_loggers()


READ_TIMEOUT_SECONDS = 15


class Refused(Exception):
    """Only a fixed wire code, never text from a dependency."""


def connection_addresses(websocket: Any) -> tuple[Any, Any]:
    """The socket's peer and local addresses as the transport reports them."""
    return getattr(websocket, "remote_address", None), getattr(websocket, "local_address", None)


def _address(endpoint: Any) -> Any:
    if not isinstance(endpoint, (tuple, list)) or not endpoint or not isinstance(endpoint[0], str):
        return None
    try:
        address = ipaddress.ip_address(endpoint[0].split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address


def configured_networks(environ: dict[str, str] | None = None) -> tuple:
    """The host's named private networks. Empty, or any invalid entry, names none."""
    raw = (environ if environ is not None else os.environ).get(sv.NETWORKS_ENV, "")
    networks = []
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            continue
        if "/" not in entry:
            return ()
        try:
            networks.append(ipaddress.ip_network(entry))
        except ValueError:
            return ()
    return tuple(networks)


SERVED_NAMES_ENV = "PENTACLE_SECRET_VIEW_SERVED_NAMES"
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def configured_names():
    """Exact DNS names served by this daemon, independent of its interface binds."""
    names = set()
    for entry in os.environ.get(SERVED_NAMES_ENV, "").split(","):
        if not entry.isascii():
            return set()
        name = entry.strip().lower()
        if (not name or len(name) > 253 or not any(c.isalpha() for c in name)
                or any(not _DNS_LABEL.fullmatch(label) for label in name.split("."))):
            return set()
        names.add(name)
    return names


def _matching_origin(headers, auth, local, port):
    """A supplied Origin must match both Host and the actual listener."""
    if headers is None:
        return False
    items = headers.raw_items() if hasattr(headers, "raw_items") else headers.items()
    origins, hosts = [], []
    for name, value in items:
        if name.lower() == "origin":
            origins.append(value)
        if name.lower() == "host":
            hosts.append(value)
    if not origins:
        return len(hosts) <= 1
    if len(origins) != 1 or len(hosts) != 1 or not isinstance(port, int) or not 1 <= port <= 65535:
        return False
    origin, host = origins[0], hosts[0]
    if not isinstance(origin, str) or not origin.isascii() or not isinstance(host, str) or not host.isascii():
        return False
    tls = auth.get("transport_tls") is True
    scheme, default = ("https", 443) if tls else ("http", 80)
    suffix = "" if port == default else f":{port}"
    allowed = configured_names()
    if not tls:
        allowed.add(f"[{local}]" if local.version == 6 else str(local))
    return any(origin.lower() == f"{scheme}://{name}{suffix}"
               and host.lower() in (name + suffix, f"{name}:{port}") for name in allowed)


def connection_vouched(websocket: Any, auth: dict) -> bool:
    """Verify actual transport, endpoints, negotiated extensions and the native Origin if present."""
    protocol = getattr(websocket, "protocol", websocket)
    # Neither SocketRocket nor the permitted test client negotiates any extension.
    if getattr(protocol, "extensions", None) not in ([], ()):
        return False
    peer_endpoint, local_endpoint = connection_addresses(websocket)
    peer, local = _address(peer_endpoint), _address(local_endpoint)
    if peer is None or local is None or peer.is_loopback or local.is_loopback or len(local_endpoint) < 2:
        return False
    headers = getattr(getattr(websocket, "request", None), "headers", None)
    if headers is None:
        headers = getattr(websocket, "request_headers", None)
    if not _matching_origin(headers, auth, local, local_endpoint[1]):
        return False
    if auth.get("transport_tls") is True:
        return True
    networks = configured_networks()
    return (any(peer.version == n.version and peer in n for n in networks)
            and any(local.version == n.version and local in n for n in networks))


class SecretReveal:
    def __init__(self, notify: Any, *, store: Any = None, clock: Callable[[], float] | None = None) -> None:
        self._notify = notify
        self._store = store
        self._clock = clock or notify.secret_view_now
        self.running = set()
        self._issued = {}

    # Read late: the daemon wires the store after construction.
    @property
    def store(self) -> Any:
        if self._store is None:
            self._store = self._notify.__dict__.get("_secret_view_store") or SsmSecretStore(for_view=True)
        return self._store

    def wire_handlers(self):
        return {"secret.reveal_open": self.open, "secret.reveal": self.reveal}

    async def open(self, msg, *, admit_operator=None):
        return await self._handle(msg, admit_operator, opening=True)

    async def reveal(self, msg, *, admit_operator=None):
        return await self._handle(msg, admit_operator, opening=False)

    async def _handle(self, msg, admit_operator, *, opening):
        verb = "secret.reveal_open" if opening else "secret.reveal"
        qid = msg.get("question_id")
        fields = {"request_id": msg.get("request_id"), "question_id": qid}
        auth = msg.get("_auth_context") or {}
        if auth.get("operator_authenticated") and auth.get("connection_client") == PHONE_CLIENT:
            fields["credential_id"] = auth.get("credential_id")
        if not opening:
            fields["challenge_id"] = msg.get("challenge_id")
        try:
            admission, principal, credential = self._caller(msg, admit_operator)
            fields["credential_id"] = credential
            if not isinstance(qid, str) or not qid:
                raise Refused("secret_view_request_invalid")
            if opening:
                response = await self._open(msg, qid, credential, admission, principal)
            else:
                response = await self._redeem(msg, qid, credential, admission, principal)
            return {"type": verb + ".ok", "ok": True, **fields, **response}
        except Refused as refusal:
            code = refusal.args[0]
        except secret_view_store.ChallengeUsed:
            code = "secret_view_challenge_invalid"
        except Exception as exc:
            log.warning("secret view refused error=%s", type(exc).__name__)
            code = "secret_view_failed"
        return {"type": verb + ".error", "ok": False, **fields, "error_code": code, "error": code}

    def _caller(self, msg: dict, admit_operator: Any
                ) -> tuple[Callable[[], str | None], str, str]:
        """The admitted phone: its admission closure, principal and credential id. Refused before any read."""
        admission = admit_operator() if admit_operator is not None else None
        principal = admission() if admission is not None else None
        auth = msg.get("_auth_context") if isinstance(msg.get("_auth_context"), dict) else {}
        if not principal or auth.get("operator_authenticated") is not True or auth.get("token_verified") or auth.get("service_attempted") \
                or auth.get("service_authenticated") or auth.get("local_admin_verified"):
            raise Refused("secret_view_unauthorized")
        if auth.get("connection_client") != PHONE_CLIENT:
            raise Refused("secret_view_phone_required")
        if not self._notify.secret_view_on():
            raise Refused("secret_view_disabled")
        if not connection_vouched(msg.get("_client_websocket"), auth):
            raise Refused("secret_view_connection_refused")
        if not auth.get("credential_id") or principal != "operator:" + auth["credential_id"]:
            raise Refused("secret_view_unauthorized")
        return admission, principal, auth["credential_id"]

    async def _open_card(self, qid: Any, now: float) -> tuple[dict, dict]:
        if not isinstance(qid, str) or not qid:
            raise Refused("secret_view_request_invalid")
        question = await self._notify.secret_question(qid)
        if question is None:
            raise Refused("secret_view_request_invalid")
        envelope = question.get("envelope") if isinstance(question.get("envelope"), dict) else {}
        card = envelope.get("card")
        if (not sv.is_secret_view_card(card) or not isinstance(card.get("secret_view"), dict)
                or set(card["secret_view"]) != sv.DAEMON_KEYS | sv.ASK_KEYS):
            raise Refused("secret_view_request_invalid")
        if question.get("state") != "open":
            raise Refused("secret_view_closed")
        if deadline_epoch(card) <= now:
            raise Refused("secret_view_expired")
        if not await self._notify._producer_is_current(question):
            raise Refused("secret_view_closed")
        if not sv.view_name_allowed(card["secret_view"]["name"]):
            raise Refused("secret_view_name_not_allowed")
        return question, card["secret_view"]

    async def _active_key(self, credential_id: str) -> dict:
        key = await self._notify.secret_view_key(credential_id)
        if not usable_key(key) or key["credential_id"] != credential_id:
            raise Refused("secret_view_no_key")
        return key

    async def _open(self, msg, qid, credential, admission, principal):
        question, view = await self._open_card(qid, self._clock())
        try:
            key = await self._active_key(credential)
        except Refused:
            # The authenticated phone passed transport admission but has no usable approval key.
            await self._notify._db.call("secret_view_no_key", qid, question["producer_stream_id"], credential)
            raise
        now = int(self._clock())
        if not self._current(msg, admission, principal, view["expires_at"]):
            raise Refused("secret_view_expired")
        row = {
            "challenge_id": str(uuid.uuid4()), "request_id": qid, "store": view["store"], "name": view["name"],
            "credential_id": credential, "key_id": key["key_id"], "key_fingerprint": key["fingerprint"],
            "asker_stream_id": question["producer_stream_id"],
            "asker_generation": question["producer_session_generation"],
            "nonce": base64.b64encode(secrets.token_bytes(32)).decode("ascii"),
            "expires_at": min(now + sv.CHALLENGE_TTL_S, view["expires_at"]),
        }
        binding = (qid, credential)
        live = self._issued.get(binding)
        live_id = live[0] if live and live[1]() is msg["_client_websocket"] else None
        row = await self._notify._db.call("secret_view_open_challenge", row, now, live_id)
        # A connection is a process-local capability. A restart or reconnect requires a fresh tap.
        self._issued = {k: v for k, v in self._issued.items() if v[2] > now}
        self._issued[binding] = (row["challenge_id"], weakref.ref(msg["_client_websocket"]), row["expires_at"])
        return {"challenge": {**{k: row[k] for k in sv.CHALLENGE_FIELDS},
                              "challenge_bytes": base64.b64encode(sv.challenge_bytes(row)).decode("ascii")}}

    def _current(self, msg, admission, principal, expires):
        return (self._notify.secret_view_on() and self._clock() < expires and admission() == principal
                and connection_vouched(msg["_client_websocket"], msg["_auth_context"]))

    async def _check_key(self, row):
        key = await self._active_key(row["credential_id"])
        if key["key_id"] != row["key_id"] or key["fingerprint"] != row["key_fingerprint"]:
            raise Refused("secret_view_no_key")
        return key

    async def _redeem(self, msg, qid, credential, admission, principal):
        cid = msg.get("challenge_id")
        issued = self._issued.get((qid, credential))
        if not issued or issued[0] != cid or issued[1]() is not msg["_client_websocket"]:
            raise Refused("secret_view_challenge_invalid")
        del self._issued[qid, credential]
        self.running.add(cid)
        try:
            row = await self._notify._db.call("secret_view_begin_try", cid, qid, credential, self._clock())
            try:
                return await self._verify_and_claim(row, msg, qid, cid, admission, principal)
            except Exception:
                # Applies only before a durable read claim. A claimed card stays spent even on crash.
                await self._notify._db.call("secret_view_refused", row)
                raise
        finally:
            self.running.discard(cid)

    async def _verify_and_claim(self, row, msg, qid, cid, admission, principal):
        key = await self._check_key(row)
        if not verify_signature(key["spki"], msg.get("signature"), sv.challenge_bytes(row)):
            raise Refused("secret_view_signature_invalid")
        question, view = await self._open_card(qid, self._clock())
        if (row["store"] != "ssm" or not sv.valid_parameter_path(row["name"])
                or any(row[k] != view[k] for k in ("store", "name", "asker_stream_id", "asker_generation"))
                or row["asker_stream_id"] != question["producer_stream_id"]
                or row["asker_generation"] != question["producer_session_generation"]):
            raise Refused("secret_view_challenge_invalid")

        def valid():
            return sv.view_name_allowed(row["name"]) and self._current(msg, admission, principal, row["expires_at"])

        if not valid():
            raise Refused("secret_view_closed")
        await self._notify._db.call("secret_view_claim_read", cid, self._clock())
        return await self._release(row, question, msg, valid)

    async def _release(self, row, question, msg, valid):
        """The durable claim already bars every other read, including after a crash."""
        value = None
        failure = "read_not_started"
        try:
            try:
                await self._check_key(row)
                if not valid():
                    raise Refused("secret_view_closed")
                pin_library_loggers()
                pin_websockets_loggers()
                read = self.store.get_parameter
                failure = "failed"
                # Bound the entire wait, including executor queue and SDK setup. A late
                # worker result cannot complete the already spent card.
                value = await asyncio.wait_for(asyncio.to_thread(read, row["name"]), READ_TIMEOUT_SECONDS)
                if not sv.valid_value(value):
                    raise Refused("secret_view_failed")
                await self._check_key(row)
                await self._open_card(row["request_id"], self._clock())
                if not valid():
                    raise Refused("secret_view_closed")
            except Exception as exc:
                log.warning("secret view did not complete error=%s", type(exc).__name__)
                await self._notify.secret_view_finish(question, row, failure, msg)
                raise Refused("secret_view_failed") from None
            await self._notify.secret_view_finish(question, row, "shown", msg)
            await self._check_key(row)
            if not await self._notify._producer_is_current(question) or not valid():
                raise Refused("secret_view_closed")
            return {"padded_value": sv.pad(value)}
        finally:
            value = None


for _verb in (SecretReveal.open, SecretReveal.reveal):
    _verb.takes_operator_admission = True
