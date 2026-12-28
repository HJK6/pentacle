"""Public offline Secure Enclave vectors. No signing code or private material in tests."""
import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import secret_reveal
from _shared import secret_view as sv
from secret_view_keys import verify_signature
from test_secret_reveal import CREDENTIAL, GEN, LEAD, PARAM, QID, journey  # noqa: F401


def vector(version):
    path = Path(__file__).parent / "fixtures" / f"secret_reveal_hardware_{version}.json"
    return json.loads(path.read_text())


def fields(sample):
    fingerprint = hashlib.sha256(base64.b64decode(sample["spki"], validate=True)).hexdigest()
    return dict(challenge_id="806cb578-be45-48f4-9d0c-0ea0ee9c979e", request_id=QID,
                store="ssm", name=PARAM, credential_id=CREDENTIAL, key_fingerprint=fingerprint,
                asker_stream_id=LEAD, asker_generation=GEN,
                nonce="htc7nHAJhW0szt4lgqW6eJddqDHF1PhTP7FyrZtMZ4I=", expires_at=1798054140)


def test_both_public_signatures_are_authentic_but_only_v2_matches_current_framing():
    old, current = vector("v1"), vector("v2")
    for sample in (old, current):
        message = base64.b64decode(sample["challenge_bytes"], validate=True)
        assert verify_signature(sample["spki"], sample["signature"], message)
    assert not verify_signature(old["spki"], old["signature"], sv.challenge_bytes(fields(old)))
    actual = sv.challenge_bytes(fields(current))
    assert actual == base64.b64decode(current["challenge_bytes"])
    assert not verify_signature(old["spki"], current["signature"], actual)
    for key, value in fields(current).items():
        changed = {**fields(current), key: str(value) + "1"}
        assert not verify_signature(current["spki"], current["signature"], sv.challenge_bytes(changed))


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_signed_phone_request_at_deadline_and_replay(journey, monkeypatch, expired):
    j = journey
    sample = vector("v2")
    expected = fields(sample)
    j.phone.row.update(spki=sample["spki"], fingerprint=expected["key_fingerprint"])
    assert (await j.ask())["type"] == "prompt.ask.ok"
    with monkeypatch.context() as patch:
        patch.setattr(secret_reveal, "uuid", SimpleNamespace(uuid4=lambda: expected["challenge_id"]))
        nonce = base64.b64decode(expected["nonce"])
        patch.setattr(secret_reveal, "secrets", SimpleNamespace(token_bytes=lambda n: nonce[:n]))
        challenge = (await j.open())["challenge"]
    assert challenge == {**expected, "challenge_bytes": sample["challenge_bytes"]}
    j.now = expected["expires_at"] if expired else expected["expires_at"] - 1
    response = await j.redeem(challenge, signature=sample["signature"])
    assert response["ok"] is (not expired)
    assert ("padded_value" in response) is (not expired)
    assert not (await j.redeem(challenge, signature=sample["signature"]))["ok"]
    assert j.store.reads == ([] if expired else [PARAM])
