# Hello receive time and failed-auth fan-out

## Operator challenge timing

The operator nonce expires after 10 seconds. The server compares its expiry with
the wall-clock time when the application reads the hello, before admission or
hello-ordering waits. A request-local server context carries that timestamp;
message fields cannot supply or override it. Time spent before the application
reads the frame is not covered.

An on-time hello can therefore survive an ordering wait longer than the nonce
TTL. A genuinely late arrival is refused. The nonce is still consumed by the
first authentication attempt on its socket; replay and cross-socket proofs do
not gain another attempt. Credential, proof and revocation checks still run at
authentication time. `hello.error` retains its existing `error_code` and shape.

## Rejected claimed proofs

A rejected operator proof leaves a sticky, connection-bound rejection marker.
Later hellos on that connection cannot return to native-loopback bootstrap.
`_frame_for_client` withholds all broadcast projections for the marked connection.
`broadcast()` also filters marked members before selecting a shared projection
representative, so an eligible peer cannot lend its projection to a rejected
peer and a rejected representative cannot suppress an eligible peer.
Ordinary RPC dispatch also removes the native-loopback exemption after rejection.
The queued broadcast writer checks the marker under its send lock before every
send, so a projection queued before rejection is dropped without recording it
as delivered. Direct handshake error replies remain available.

A rejected claimed proof, including replay of a consumed hello challenge, also
invalidates earlier operator trust on that socket. Cached authentication cannot
restore it after an intervening wait. Ordinary RPC admission rechecks rejection
before invoking its handler. Recovery requires a fresh socket and challenge;
the credential registry and other connections are not revoked.

Direct replies recheck rejection under the same send lock for every frame,
including asynchronous blob/history iterators and batches. A sensitive reply
still awaiting send is replaced by a minimal correlated authentication refusal,
and its remaining iterator is closed. Error responses contain no withheld
application payload. Already handed-to-transport bytes cannot be recalled.
The intentionally unauthenticated endpoint policies, including
`screen.lease.status`, are unchanged. Successful sends and earlier `auth_ok`
records remain historical evidence; rejection does not erase prior access.

The deliberate native-loopback, no-claim bootstrap remains available. An Origin
header removes that exception, including empty and `null` Origin values. Remote
unauthenticated clients do not gain broadcast access. Existing authenticated
operator, seat and scoped projection policies remain unchanged.

## Whole-connection delivery evidence

Every `conn_diag` close record adds `non_handshake_tx`: the number of successful
frame sends other than `welcome` and `hello.error`. Direct and broadcast sends
both contribute, including frames sent before a proof rejection. Failed sends
do not contribute. Existing traffic buckets and `tx_messages` remain unchanged;
the handshake frames still belong to the `other` traffic bucket.

## Focused controls

`tests/test_server_hello_receive_time.py` drives the application receive path,
including a real 11-second ordering wait and nonce/proof/revocation controls.
`tests/test_server_fanout_auth_boundary.py` uses the real application read,
authentication, broadcast and writer paths with an in-memory transport adapter.
It covers the 3-by-3 transport/hello-state matrix, both mixed-group orders and
valid operator, seat and scoped principals, plus rejected-proof RPC admission
and rejection while queued inventory waits for the writer lock. Existing browser-origin and smoke
connection-logging tests additionally exercise disposable local WebSocket
servers. No production endpoints are needed.

`tests/test_server_rejection_egress.py` covers the direct-lock race, previously
authenticated remote/native/Origin sockets, rejection across iterator and
authentication waits, minimal errors, and fresh-socket recovery with the same
credential.
