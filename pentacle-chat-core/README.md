# pentacle-chat-core

A small, dependency-free TypeScript library that normalizes coding-agent
provider observations into a common chat-stream event vocabulary. It performs no
I/O: functions take plain objects and return plain objects, so a caller supplies
its own input source, persistence, and transport.

## Install

No published lockfile is required; `npm install` resolves everything (the
library declares no runtime dependencies, so this only fetches dev tooling):

```sh
npm install
```

## Typecheck and test

Everything runs from source against the checked-out tree — there is **no build
step**. The package entry point (`main`/`types`) is `./src/index.ts`; consumers
import the TypeScript source directly.

```sh
npm run typecheck        # tsc --noEmit over src
npm test                 # runs tests/*.test.ts (node --test via tsx) + test typecheck
```

All commands are offline and deterministic; none need a network, a service, or a
production port. Fixtures use synthetic identifiers and example text only.

## Use as a dependency

Vendor this directory into a consumer and reference it with a local `file:`
dependency (for example `"pentacle-chat-core": "file:./pentacle-chat-core"`);
the consumer's bundler compiles the TypeScript source. There is no separate
compiled artifact to publish.

Transcript display uses each item's own timestamp, oldest first, with the existing
sequence and stable identity breaking ties. Arrival/backfill sequence never wins
over a different timestamp, and tool results keep their own time. The visible
window is selected chronologically; retained pending sends stay visible in their
chronological position. Ingestion cursors and message identity are unchanged.

The spawn intent helpers project the server's host-specific profile, build a
request with explicit choice provenance, and retain an idempotency key while a
response is uncertain. Keep the key while a launch is queued or starting,
including a temporary gap in the session list. Release it on observed
success or a definitive refusal. A changed request cannot reuse an
unresolved intent.
The caller owns the keeper's lifetime and must retain it across any remount or
reconnect that represents the same intent; a new keeper represents a new start.
The daemon remains responsible for durable reservation and replay.

For private conversations, save the confirmed draft with its original
`requestId` in the caller's private storage before calling `buildDirectStart`.
Pass that same draft after reconnect. The builder returns null for a
cancelled draft and never invents an ID. Omitted model and effort choices
stay omitted so the server can reserve the selected host's defaults once.
