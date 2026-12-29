# Daemon network access

The daemon defaults to loopback. Connections whose actual peer is IPv4 or IPv6
loopback can use ordinary local CLI bootstrap, including the initial spawn.
The privileged `grant_token`, `spawn_freeze` and `spawn_unfreeze` methods require
an authenticated operator or actual native loopback plus the daemon-user
local-admin credential, even on the local machine. Anonymous local callers
receive `operator_auth_required` before any token or spawn-admission change.
A claimed client name, host, sender or authorization context establishes no
authority. Browser Origin requests do not qualify as native loopback.

For an operator shell without a seat identity, the CLI loads the existing
owned, nonsymlink, mode-0600 `~/.config/pentacle-stream/local-admin.token` file
when sending those three methods to a loopback URL. It never prints that
credential or sends it to a remote endpoint. Missing or unsafe proof fails
closed. Seat, service and ambiguous identities do not automatically borrow
this credential; use their sanctioned authority or an operator shell.
To mint a token for an existing untokened session, run
`agent-orch grant-self-token --stream node:session` from a fresh operator shell
on the daemon host. The old token-less env-seat bootstrap is refused; a claimed
`AGENT_ORCH_STREAM_ID` alone grants no privilege. Normal launches already
provision seat credentials.

Before exposing the daemon on a LAN or VPN for mobile, provision a separate
operator credential for each UI client with `services/chat-stream-v2/tools/operator_auth_cli.py`.
The web host uses a private credential-envelope file configured with
`chatStream.tokenPath`. The UI answers the daemon's welcome challenge during
hello. Invalid or absent authentication receives `hello.error`; it does not
receive an inventory or subscribe to broadcasts.

Remote agent CLI connections authenticate with their launch-provisioned seat
token. Persistent clients, snapshots and one-shot RPCs carry that identity.
After a verified hello, the socket may omit repeated tokens; the daemon retains
only the token hash and owner and revalidates the open seat on each RPC. Closed
or replaced tokens fail. An explicitly invalid token cannot fall back to an
earlier valid identity. Existing self/parent authorization checks still apply.
By default a verified seat credential **cannot** grant tokens, set
`role=nexus`, or freeze/unfreeze spawning — those privileged operator RPCs
require operator authority (or, for the three methods above, verified local-admin
proof). Setting `role=nexus` retains its separate parent/operator authorization.

A headless/CLI installation, where agents are the only operator interface, may
opt into **seat operator authority** by setting
`PENTACLE_SEAT_OPERATOR_AUTHORITY=1` on the daemon (a deploy-window restart
action). While enabled, a verified **internal** seat is treated as an
authenticated operator and so may invoke `grant_token`, `spawn_freeze`,
`spawn_unfreeze` and `role=nexus`. The same single policy gates both the
operator context minted at authentication and the `role=nexus` grant, so they
never diverge. This never applies to an external/restricted ("Dot") principal
in any mode, loopback included: a Dot seat can never become an authenticated
operator, switch the mode, mint or elevate identities, expand its scope, or
fabricate an operator dispatch. Unverified, expired, wrong-seat and anonymous
connections remain fail-closed regardless of the flag.

Scope of the opt-in: `grant_token`, `spawn_freeze`, `spawn_unfreeze` and
`role=nexus` are illustrative, not exhaustive. When enabled, the daemon mints a
full operator context on the verified internal seat — `operator_authenticated`
true, `operator_principal` `agent:<seat>`, `operator_authority_source`
`stream_token` — so **every** code path gated on operator authentication treats
that seat as the operator, including non-RPC consumers such as assistant-composite
input and answering operator questions. That breadth is intentional for a
headless install where agents are the only operator interface; it is exactly why
the flag defaults OFF and should stay OFF on any deployment with a human operator
surface. Enable it only with that whole-context grant in mind, not just the four
named RPCs.

A fresh operator CLI with no seat credential should run on the daemon machine
(directly or over SSH), or use the enrolled UI to start an agent. Legacy token
strings and arbitrary `from_stream_id` claims do not authenticate remote access.
Authentication errors fail promptly instead of being retried as timeouts.

Unauthenticated network routes are limited to ping, hello, enrollment redemption,
and the satellite `event.push`/`host.stats` routes. Enrollment requires its valid
one-time code; satellite routes independently verify the configured push secret
before writes. These exceptions do not grant UI subscriptions or operator authority.
The explicitly configured system-producer credential can use RPC mode, without
receiving an inventory subscription.
The [daily brief principal](wmi_brief_tell.md) has a separate private credential
and may send only bounded GATE tells to its two configured destinations. Its
`request_id` and `tell_id` use 1–120 characters from `[!-~]` (printable ASCII
without whitespace); spaces add no ID value and complicate logs and receipts,
while the WMI sender uses UUIDs.

## Phone approval keys

Lifecycle approval is separate from operator socket authentication. A registered P-256 key signs the daemon's stored challenge; this proves key possession, not remote Face ID or hardware attestation. Each iPhone signature uses the existing Face-ID-only Secure Enclave policy. Sign-in creates no Approval key, offer or lifecycle grant.

Choose a mobile credential explicitly with `agent-orch consent-key devices`, then `agent-orch consent-key offer --credential <id>`. The CLI uses the actual loopback peer and daemon-user local-admin token. The host web action **Set up Approval key on phone** instead requires its fresh operator credential. Seats, services and phones cannot issue offers. The phone must have authenticated support for the new protocol; a supported offline phone also needs its credential-bound push registration. An old app must update; an existing active key survives without another setup.

The phone receives a setup notification, opens that exact request, and taps **Set up with Face ID** or **Not now**. Setup has no code, fingerprint readback or Settings section. Successful acceptance activates the new key atomically and retires only the expected prior key on that credential. Until success, an old active key remains usable. Offer status and exact receipts are scoped to the target phone; authorized host progress is separate. `agent-orch consent-key status <offer-id>` reads host progress and push degradation. A host may cancel a pending offer, then send a new one.

Offers and approval intents last 24 hours. Only an explicit user open creates the signing challenge, lasting at most 120 seconds. Reading, receiving, reconnecting or background delivery starts no signing timer. Duplicate open returns the same live challenge; an explicit reopen after expiry replaces its nonce/id. Each audience phone opens a challenge for its own key. Only one parent approval can apply the immutable lifecycle action. Exact signed retries return the stored receipt, with fresh auth, and cannot reactivate a revoked key. Native key metadata and signed tuples persist before send; reconnect never signs or submits automatically.

The [shared transcript fixture](consent-offer-transcript.json) specifies enrollment framing and integer expiry encoding. Its domain differs from the retired enrollment protocol. Lifecycle challenge framing remains unchanged. Migration disables old pending code/key ceremonies and mint-time challenges while retaining existing active keys and historical audit rows. Retired prepare/enroll/confirm routes fail through the normal unsupported path.

Use `agent-orch consent-key list` and `agent-orch consent-key revoke <fingerprint>` from the daemon-host shell to review or revoke a lost, invalidated or conflicting setup key. A security notification links to the exact setup offer for review and this recovery route. Also revoke a lost phone's operator credential through the existing operator-auth CLI. A key revoke does not revoke an existing lifecycle grant. Send a fresh targeted offer for replacement; no Settings recovery flow is required.

For urgent authority reduction, `agent-orch lifecycle revoke --emergency --reason <why>` retains actual loopback plus the daemon-user-only local-admin token (0600). The CLI never displays that token. There is no emergency designation. The daemon-user shell remains the trust root; this does not defend against host compromise or prove which physical device owns a copied operator credential.

Consent OS delivery uses Expo→APNs. Configure `EXPO_PROJECT_ID` on the sender to the app's EAS UUID; `EXPO_ACCESS_TOKEN` is optional unless that project's enhanced push security requires it. The app's `apple.pushEnvironment` must match its signed `aps-environment` entitlement (development by default, preserving the existing installed signing profile). Registration binds host, fresh mobile credential, token, project and environment; legacy unbound DynamoDB tokens are ineligible. Rotation and removal affect only the authenticated owner. Switching accounts unregisters on the old socket first. If that socket was unavailable, an active login keeps its address. A new mobile login can register the same address once the credential registry confirms revocation or deletion of the old login. An unreadable registry blocks the change. Keys, approvals and pending deliveries stay with their original login.

Committed requests enqueue bounded durable transport work. Dispatch revalidates authority before sending outside the authority lock. Expo tickets are polled for receipts after fifteen minutes, with separate bounded retries; process loss cannot restart an unlimited send loop. An old invalid-token receipt cannot remove a rotated registration. Missing permission, registration, sender/project or provider failure is reported as degraded status. Push contains only generic copy and opaque host/request ids; taps are untrusted navigation hints and must authenticate to read/open. A provider receipt proves provider handoff, not physical OS display. In-app automatic presentation remains a fallback.

## Optional named phone views

A full mobile login can have a personal view of the shared assistant. These
views organize messages and dashboard choices. Both operators retain the
same access to the assistant, its context, authorized threads and push alerts.
The display name grants no authority. Anyone with shared access can still
ask about another person's messages.

In the daemon's private environment, set `PENTACLE_HOME_PROFILES` to a JSON
object with a primary name and a mapping of existing full operator credential IDs
to stable names. Use the ID alone. Keep proof material and enrollment data
out of this mapping. A synthetic example follows.

```json
{"primary":"River","logins":{"example-phone-a":"River","example-phone-b":"Brook"}}
```

Use 1–40 letters, digits, underscores, periods or hyphens, starting with a
letter, digit or underscore. The primary must appear in the map. Unmapped
phones and absent or invalid configuration retain the shared experience.
Changing a mapping affects future messages. It never changes stored authors.
Keep the same name when rotating a phone's credential to retain its view.
Removing the setting and reconnecting after the normal daemon rollout
restores the shared view without deleting received messages or preferences.

The daemon stamps the sender at admission from the verified operator principal.
Each reply inherits all of its original senders once, including a reply to
multiple messages. Unassigned history, replies to unassigned inputs and
unaddressed posts appear in the primary view. A secondary view starts with
its first accepted input. Source resolution uses the stored message ID and
stream, independent of which page a phone has loaded.

For an associated Home question, the bound desk passes `--home-message ID`
to `agent-orch prompt ask` for each answered input. For an unlinked question
or an `assistant publish --proactive` post, pass `--home-person NAME` once
per intended person. Reply messages already have source IDs. A question has
one answer state across all of its views. Existing consent and push routing
remain in effect.

### Dashboard lists

The current front desk can read, replace or clear a person's hidden dashboard IDs.
Each command returns the stored selection. These examples use a synthetic name.

```sh
agent-orch dashboard visibility --person Brook
agent-orch dashboard visibility --person Brook --hide design weather
agent-orch dashboard visibility --person Brook --all
```

New boards appear by default. The private service stores the selection by name
and updates connected clients without a restart. Only existing lists change.
A hidden board can still open from a link or a review. A missing mapping leaves
the list unchanged. No dashboard setting changes a grant or the shared catalog.

For Web, map the dedicated workstation's operator credential ID to the same
person as their phone. The host shares one daemon connection across its tabs.
Use a dedicated identity host with its single matching operator login. The
verified Web operator receives only the list for that workstation. Unmapped
hosts and other viewers retain the standard menu. Do not assign one shared
workstation credential to multiple people.

## Phone-only secret viewing

Optionally set `PENTACLE_SECRET_VIEW_ALLOWED_NAMES` to a JSON list of exact, case-sensitive parameter paths such as `["/example/trial"]`. Unset allows any valid name. An empty or invalid list denies all viewing. Restart the daemon after changing it. The restriction applies to new requests and existing cards, and leaves entry unchanged.

Keep `PENTACLE_SECRET_VIEW_CARDS` unset by default. Enable only after independent review, updated Web and phone clients, verified signing identity and operator authorization. Older clients may offer generic answer controls. The service refuses those answers. To roll back, disable the switch and restart the service before reverting clients. The service refuses new requests and approvals and sweeps open cards to expired. Existing secret entry has its own switch.

The authenticated phone snapshot advertises `secret_reveal_v2` only when consent is available. Both RPCs require the same authenticated `pentacle-mobile` connection. Loopback and negotiated compression are refused. The native iOS socket supplies an Origin. When present it must match the listener scheme, port and Host header. Both listeners accept only exact ASCII DNS names from the comma-separated daemon setting `PENTACLE_SECRET_VIEW_SERVED_NAMES`. Unset or malformed lists authorize no names. Configure only names served by that listener with no page at that origin. Plain WebSocket also accepts the listener's exact local IP literal. An opaque origin, a forwarded hostname or a name chosen by the client cannot authorize a connection. A connection without an Origin still needs full phone admission. It uses the daemon's own TLS listener or has both endpoints inside CIDRs named in `PENTACLE_SECRET_VIEW_NETWORKS`. An invalid or empty setting grants no plain connections. There is no additional encryption layer between that connection and the daemon.

1. `secret.reveal_open` takes the durable `question_id`. The daemon binds a fresh challenge to that connection and the current enrollment for at most 120 seconds, capped by the card deadline. Opening again on the same connection returns the pending challenge while it is valid.
2. The phone reconstructs the signed bytes from the card, its local key and the challenge. Each field starts with its UTF-8 byte length as an unsigned 32-bit big-endian integer. The ordered fields are `pentacle-secret-reveal-v2`, `challenge_id`, `request_id` (the durable question ID), `store`, `name`, `credential_id`, `key_fingerprint`, `asker_stream_id`, `asker_generation`, `nonce` (32 random bytes in base64) and `expires_at` (decimal epoch seconds). The separate RPC request ID correlates the reply.
3. `secret.reveal` takes the durable ID, challenge ID and base64 DER P-256 signature over those bytes using SHA-256. Verification uses the current credential's active consent key. The daemon consumes the attempt before verification and commits an exclusive read claim before calling SSM. A restart invalidates outstanding socket approvals. An interrupted read claim cannot be reused.
4. The daemon uses its configured region and needs `ssm:GetParameter` with decryption and appropriate KMS permission. It rejects empty, NUL-containing, invalid UTF-8 or over-4096-byte values. After rechecking authorization, the daemon commits the question receipt, used challenge and metadata-only audit together before returning a base64 encoding of exactly 4096 bytes padded with NULs. Only the signing socket receives this field. Shown records a release decision. A lost response still consumes the card.
5. Audit rows include time, request and attempt IDs, asker, store, parameter name, outcome and, when applicable, credential and public key fingerprint. They contain no value, signature, length or value digest. Keep AWS and WebSocket logging pinned. This feature does not isolate the daemon's AWS identity from other processes with the same host access.

A decline records the authenticated operator credential when available. It does not use an approval key. An approval that arrives on another connection or after the challenge has expired can be refused before an attempt is claimed. Those refusals do not necessarily produce an individual audit row. Absence of a row cannot establish that no approval was attempted.
