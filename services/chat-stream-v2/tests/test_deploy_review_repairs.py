"""Regression journeys from the first lane B final-candidate review."""
from _shared import operator_auth
from tools.live_window import core


def test_authenticated_operator_hello_negotiates_composite_history(tmp_path):
    token = tmp_path / 'synthetic-token'
    token.write_text(operator_auth.encode_envelope('00000000-0000-4000-8000-000000000001',
        'pentacle', b'x' * operator_auth.AUTH_PROOF_BYTES))
    nonce = operator_auth.encode_b64url(b'n' * operator_auth.AUTH_NONCE_BYTES)
    hello = core.operator_hello(token, {'auth': {'operator': {'nonce': nonce}}})
    assert hello.get('capabilities', {}).get('assistant_composite_v1') is True


def test_fd_history_wait_is_small_and_spaced(monkeypatch):
    from tools import release_fd_check as check
    from .test_release_fd_check import install
    calls = install(monkeypatch, [])
    sleeps = []
    monkeypatch.setattr(check.time, 'sleep', sleeps.append)
    assert check.run_check('ws://owned.invalid', token_path=None, target_sha='a' * 40)['outcome'] == 'failed'
    history = next(call for call in calls if call['type'] == 'request_stream_events')
    assert history['limit'] <= 40 and sleeps[0] >= 2
