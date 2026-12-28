"""Verify signatures against the currently enrolled phone credential."""
from __future__ import annotations

import base64
import binascii
import logging
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

SERVICES_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICES_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICES_ROOT))

from cryptography.exceptions import InvalidSignature  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402


log = logging.getLogger("chat_streamd_v2.secret_view")

PHONE_CLIENT = "pentacle-mobile"

KeyReader = Callable[..., Awaitable["dict | None"]]


def verify_signature(spki: Any, signature: Any, message: bytes) -> bool:
    """An ECDSA P-256 SHA-256 signature, DER and base64, by the key in ``spki``, as consent verifies them."""
    try:
        public = serialization.load_der_public_key(base64.b64decode(spki, validate=True))
        if not isinstance(public, ec.EllipticCurvePublicKey) or not isinstance(public.curve, ec.SECP256R1):
            return False
        public.verify(base64.b64decode(signature, validate=True), message, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError, TypeError, binascii.Error):
        return False
    return True


def usable_key(key: Any) -> bool:
    return (isinstance(key, dict) and key.get("state") == "active" and bool(key.get("spki"))
            and bool(key.get("fingerprint")) and bool(key.get("key_id")) and bool(key.get("credential_id")))


def active_key_reader(store: Any, registry: Any) -> KeyReader:
    """Read by credential on the feature reader, outside the host-transfer lock. Fail closed."""
    async def read(credential_id: str) -> dict | None:
        from _shared import operator_auth

        def op(conn: Any) -> dict | None:
            cursor = conn.execute(
                "SELECT key_id, credential_id, spki, fingerprint, state FROM v2_consent_keys "
                "WHERE credential_id=? AND state='active'", (credential_id,))
            row = cursor.fetchone()
            return dict(zip([c[0] for c in cursor.description], row)) if row else None
        try:
            key = await store.read_feature(op)
        except Exception as exc:  # noqa: BLE001 - FeatureReadTimeout or a reader error: no key allows nothing
            log.warning("secret view key unreadable error=%s", type(exc).__name__)
            return None
        if key is None:
            return None
        with operator_auth.file_lock(registry.path.with_suffix(registry.path.suffix + ".lock")):
            record = dict(registry.load().credentials).get(key["credential_id"])
        if not isinstance(record, dict) or record.get("revoked_at") or record.get("client_kind") != PHONE_CLIENT:
            return None
        return key
    return read
