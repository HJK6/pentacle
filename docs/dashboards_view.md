# Dashboards view

Dashboards presents one ordered list with two kinds of entry:

- **Built-in:** code rendered inside Pentacle, including generic reports and
  trusted in-page web adapters.
- **Hosted:** an HTTPS web app served by a fleet machine. Web opens it in the
  dashboard panel; mobile hands it to the system browser.

The catalog alone controls membership, order and visibility. The renderer walks
`boards[]` in array order and omits entries with `visible:false` (default: true).
Registered code resolves built-in IDs; it does not add, prepend or sort list
items. A missing implementation stays unavailable in its catalog position.
There is no separate retired group or profile visibility override. Chat and room
controls are unchanged; `panel-dashboards`, `dashboard-list` and
`dashboard-content` remain stable DOM IDs.

## Packaging and access

Design is the only dashboard shipped with public Pentacle. Public source keeps
generic dashboard support: the registry, the catalog loader with its SRI
web-adapter loader, the report board, the hosted panel, the authenticated
private file route, the private server-module hook, the catalog schema and
commands, and Design. Public Design does not publish private boards or mockups.

Every other dashboard's implementation, assets and catalog entry live in a
private, host-local source and reach a host only through its
[runtime catalog](#runtime-catalog). Only the operator identity reaches them,
including by direct URL.

**New web menu.** Dashboards on `/` lists Design, then the catalog's visible
`hosted-view` entries and the `web-adapter` entries it can host, in catalog
order. The new web grants only the asset actions (`assetList`, `assetGet`); a
board that needs host context such as `household`, `assistantState`, `lanes` or
`navigate` stays in the catalog but is unavailable on web. Its private adapter
and backing data remain intact. Without a configured catalog the menu is Design
alone. A web-adapter entry mounts in the dash card
through the shared catalog loader (SRI, versioned `/dashboards/private/<v>/`
files, register-only-own-id) with its loading, error and unavailable states, and
unmounts on close or switch. The adapter receives
`{ mode: 'interactive', width, target, onClose, onFullScreen, apiBase, actions }`;
`apiBase` is `/dashboards/private-api/<board id>/`. `target` is the path a
typed chat link carried, one to three segments, or `[]` when the board opens
from the menu or a link without a target. The card supplies the board
name, Full screen and Close.

**App embed page.** `GET /next/embed/dashboard/<id>[/<segment>]{0,3}` serves
`next/dashboard-embed.html`, which mounts that `web-adapter` alone, full window,
in the cosmic theme, with `{ mode: 'embed', width, target, apiBase, actions }`.
An adapter uses its phone layout when `mode` is `embed`. The page has no bridge
to the daemon: `GET /api/dashboard-embed/<id>` returns a one-board catalog
(version, package, libs, script, style and hashes) that the host resolved from
the live catalog, and the page loads it through the shared catalog loader with
the same integrity checks as the shell (`server/dashboard_embed.js`). Both
routes answer only a GET from the operator viewer on an identity host, and
only for a visible `web-adapter` with no actions. Every other case answers 404,
as private files do: a token or loopback host, a signed-in viewer who is not
the operator, another method, an unknown, hidden, hosted or action-needing
board, a fourth segment, an encoded or empty segment, a trailing slash, a query
or a fragment. A request with no signed-in viewer gets the identity host's 401
first, as on every path. The page's addresses come from the shared core's
`buildDashboardEmbedPath`; `lib/dashboard_embed_routes.cjs` reads them by the
same fixture (`pentacle-chat-core/tests/fixtures/dashboard_links_v2.json`).

**Private server modules.** The profile's `dashboards.serverModules` lists
`{ id, path, options, methods? }` entries. `id` matches
`^[a-z0-9][a-z0-9-]{0,40}$` and is unique; `path` is absolute and its realpath is
a regular file that is not group- or world-writable; `methods` defaults to
`["GET","HEAD"]`. An invalid or duplicate entry disables that id only and is
logged. The list never reaches `/api/config` or the page config.

- Modules load at host start only with `--auth tailscale` and
  `--operator-login`. Otherwise none loads and every private-api path answers 404.
- A module exports `create({ options, log })`, which returns
  `handle(req, res, subpath)` (sync or async). `subpath` is the raw, undecoded
  path below the module root without the query string; the module parses the
  query from `req.url`, decodes the subpath once and keeps file access inside its
  own root by realpath.
- The route sits directly after the identity gate. It matches
  `/dashboards/private-api/<id>/` on the raw request path only, so a normalized
  alias falls through to the static 404. A raw subpath containing an encoded dot,
  slash, backslash or NUL at any encoding depth, `..`, a backslash, NUL or an
  empty segment answers 404 without calling the module. An empty subpath (the
  module root) is allowed.
- A viewer that is not the verified operator gets 403. A method outside
  `methods` gets 405. Any method other than GET or HEAD also needs the proxy's
  Origin, the same check as the `/cc` upgrade; otherwise 403.
- Every response under `/dashboards/private-api/`, including the identity
  gate's 401, carries `cache-control: private, no-store`. The host applies it
  when headers are written, so a module cannot replace or remove it. A module that fails
  to load answers 503 for its id only and the host still starts. A throw or
  rejection answers 503 before headers and otherwise destroys the response.

Requests without a verified identity get 401 at the identity gate, before any
dashboard route. On an identity host, `/dashboards/private/<v>/` files also
answer only the operator viewer; a host without `--operator-login` serves none.
Token and loopback hosts are single-user by construction
([server README § Security](../server/README.md)) and serve the files to their
one authenticated user. The gate's viewer lives in `server/operator_viewer.js`.

## Local configuration

Use the existing exported configuration object in a private file selected by
`PENTACLE_CONFIG=/absolute/path/pentacle.config.local.js`; the loader does not
merge an overlay with the example configuration. See
[Web configuration](desktop_config.md). Restart the web host and reload its page, after profile changes.

| Key | Effect |
| --- | --- |
| `features.dashboards` | Enables the Dashboards switcher |
| `dashboards.catalogSpecId` | Locates the catalog; match the daemon's configured hosted-record command target |
| `dashboards.catalogRoot` | Web-host directory of immutable adapter versions; never sent to the renderer |

The profile locates the catalog; `dashboards.hidden`, `dashboards.showRetired`
and `dashboards.modeler3d.url` no longer control the list or hosted URL. Modeler
is a normal hosted catalog record, with no separate built-in registration.
Without a configured catalog or usable cache, there is no independently ordered
built-in fallback; an empty list reads “No dashboards configured”.

## Catalog refresh

Returning to Dashboards immediately displays the last validated catalog from
this connected browser and catalog scope, with a cached-age/refreshing label.
Repeated navigation shares one background list/get request. An unchanged
response preserves the selected board; changed catalog content reconciles it
through normal unmount/mount cleanup. Leaving the view disposes board resources
while a still-current catalog request can finish for the next entry.

Disconnects, binding/scope changes and catalog update/removal pushes invalidate
immediate reuse. Authoritative removal, denial, malformed or unsupported
responses clear provisional membership. A transport outage may display validated
cached data with an unavailable warning; restored session storage is only this
stale fallback, never immediate authenticated authority. Hosted opening always
checks the current daemon policy and identity mode.

Automatic chat asset/question refreshes coalesce by viewer while pending.
Inventories and pushes continue to update chat state while Dashboards is open;
automatic chat reads wait until Chats returns, then catch up once per dirty
viewer. Initial attachment and explicit user reads retain their normal behavior.

## Hosted URL and web admission

The daemon service owns these runtime inputs:

- `PENTACLE_HOSTED_DASHBOARD_TAILNET_SUFFIX`: permitted fleet DNS suffix.
- `PENTACLE_HOSTED_DASHBOARD_PENTACLE_ORIGIN`: canonical HTTPS Pentacle origin,
  matching the web server's configured origin.

Clients receive the nonsecret `{tailnetSuffix, pentacleOrigin, dashboardEmbed}`
policy through `hostedDashboardPolicy` on the authenticated daemon connection.
`dashboardEmbed: true` says this release's Web serves the app embed page; a
client offers adapter boards in its app only when it is present. A host
without a policy sends `null`. Readers ignore keys they do not know. Policy is never
accepted from catalog content or persisted with cached entries. Missing or
invalid policy refuses hosted writes and opening.

Admission requires an absolute, credential-free HTTPS URL on a subdomain of the
configured suffix at a DNS-label boundary. Userinfo, query strings, fragments
(including empty `?` or `#`), whitespace and backslashes are refused. Pentacle's
own hostname is refused even on another port: cookies are not port-scoped.
Commands and full-catalog publication enforce this rule. Clients recheck it
immediately before frame navigation or external opening, including cached URLs.
For example, with synthetic suffix `example-tailnet.ts.net` and Pentacle origin
`https://console.example-tailnet.ts.net`, a record may use
`https://viewer.example-tailnet.ts.net:8444/demo/`.

**Hosted web opening requires identity mode.** The web server derives
`hostedDashboardAuthMode` from its effective authentication object: `tailscale`
becomes `identity`, `token` becomes `token`, and missing or unrecognized modes
become `unknown`. It exposes that value in `window.__PENTACLE_CONFIG__` and
`/api/config`; profile, catalog, daemon and storage values cannot override it.

Before every mount, Reload/Retry or external-open action, the renderer fetches
same-origin `/api/config` with caching disabled and requires explicit `identity`
as well as current URL admission. Token/unknown modes, pending resolution,
malformed responses and failed requests keep hosted entries in place but
unavailable. They assign no iframe URL and invoke no opener. Cached identity-era
catalogs and restored selections do not authorize opening. Connection/config
invalidation removes the frame and discards the admission decision; an obsolete
asynchronous response cannot reopen it. Built-in behavior is unchanged.

Token-mode hosted opening is excluded. Enabling it requires exact
canonical-Origin enforcement on the `/cc` bridge **before dispatch**, rejecting
foreign, `null` and missing Origin, plus real-browser credential and authority
negative tests. The token cookie check alone is insufficient; token-mode refusal
is not proof of token-mode isolation.

## Hosted states and isolation

The common dashboard panel shows the selected title, loading and unavailable or
error states. Hosted navigation has a 15-second timeout; failure offers “Could
not open dashboard” and Retry. Reload removes the old frame and timer and runs
admission again. Open in new window also runs admission before opening. Leaving
the view removes the frame, handlers and timeout; late events cannot update a
new view. A frame load means navigation completed, not that the app rendered,
authenticated or passed a health check. There is no hosted health polling.

Hosted frames use `sandbox="allow-scripts allow-same-origin allow-popups"`,
`referrerpolicy="no-referrer"`, `allow="xr-spatial-tracking; fullscreen"` and
`loading="lazy"` on a distinct permitted host. Links may open a separate page;
the popup inherits the sandbox. Popup sandbox escape and top navigation remain
disallowed. Hosted links should use `target="_blank" rel="noopener noreferrer"`.
External web opening uses `noopener,noreferrer`.
Pentacle supplies no tokens, auth headers, session/config injection or action
bridge to the hosted page. The hosted app may have its own unrelated session.

Keep application hosting tailnet-only. Deployment validation must prove that
Pentacle cookies/storage and authority do not reach the hosted app: a broadly
scoped Pentacle cookie reaching it fails the isolation requirement. Real-browser
checks must exercise parent DOM/storage reads, action-request `postMessage`,
top-navigation/opener escape and foreign/null/missing-Origin `/cc` attempts,
asserting refusal and no host action. Record credential-presence booleans, never
secrets. A synthetic frame load or configuration readback does not prove this
boundary. Hosted apps fetch their own assets; no client health probe or CORS
change is required.

## Mobile

Mobile uses the same catalog order and visibility. Hosted selection and explicit
Open/Retry validate the current daemon URL policy before handing the URL to the
system browser, including cached entries, with no Pentacle session or headers
attached. The browser owns loading and unreachable-page presentation. Returning
to Pentacle does not automatically reopen the URL. Native WebView embedding is
not used. Existing supported built-ins and reports keep their native behavior;
unsupported web adapters remain unsupported.

## Runtime catalog

Personal boards arrive as the `dashboard-catalog` asset and, for trusted web
adapters, immutable files installed on the web host. The sole catalog used by
hosted-record commands has `asset_id=dashboard-catalog`. The daemon startup
option `--dashboard-catalog-spec-id` selects its spec ID and defaults to
`pentacle__dashboard_catalog`, preserving existing behavior when unset. For
example, `--dashboard-catalog-spec-id example__dashboard_catalog` selects a
different catalog. The option reaches the asset handler through the daemon's
existing startup wiring; a command's supplied spec ID cannot override it.
Configure each client's `dashboards.catalogSpecId` to the same spec. Other spec
IDs remain readable, but the commands edit only the configured target. Direct
catalog publication/deletion retains the internal fleet-seat restriction at
every spec ID, including the configured target.

Opening the Dashboards menu fetches and validates the whole catalog; selecting a
board does not refetch, and there is no catalog polling loop. The page also reads
the catalog when it loads, after an `asset.update` or `asset.removed` push for it
and after a reconnect, so chat links and the open board follow it. Changed catalog
content needs neither a host restart nor a renderer rebuild.

**Open boards.** A web adapter is mounted again when its script, styles,
libraries, actions or interval change, a hosted view when its URL changes. Any
other catalog change leaves the open board alone. A board opened by a chat link
keeps the link's `target` when it is mounted again. An entry that is missing or
hidden, and a refused catalog, close it. Each of these waits while the board holds
typed text or was touched, scrolled or typed in during the last 30 seconds, and is
looked at again every 5 seconds; until then the old version runs on with its own
styles. While the Dashboards menu is open, a missing or refused board closes at
once. The page cannot see text typed inside a hosted view. Mounting again loses the
scroll position and open rows.

**Refresh interval.** `poll_interval_ms` is 2000 to 600000. The page calls the
adapter's `pollFn` once the board is mounted and hands each answer to `update`. The
interval counts from the end of a request, so two never overlap. Without an answer
after 60 seconds the request counts as failed, its late answer is dropped and the
interval starts again. Nothing is asked while the page is hidden or its connection
to the web host is lost; a missed turn is made up once on return. A failed request
leaves the board as it is. After two in a row a line above it reads “Board not
updated”, with the reason when it is short and in words, until the next good answer.
A board that did not load, or broke while it drew an answer, shows an error card and is
mounted again at its next turn. The app embed page has its own loop: it asks from load
on, stops while it is hidden, and after a failed request shows the error card and mounts
the board again at the next interval.

**Schema.** `services/_shared/asset_schema.py` validates bounded JSON with
`schema_version:1`, `catalog_version`, `package`, `requires.host_api`, up to eight
`libs` and up to 64 `boards`. The mixed-list extension uses `requires.host_api:2`;
API-1 catalogs remain readable. Unknown keys and duplicate IDs reject the whole
catalog. Every board has `id`, `name`, `kind`, optional `description` and optional
boolean `visible`. Descriptor kinds are:

- `built-in`: resolves its ID to registered code.
- `report` and `web-adapter`: retain their existing fields and render as built-in.
- `hosted-view`: supplies `hosted.url`, without adapter code or actions.

Array position supplies order. File paths remain relative `web/<name>.js|css`
with a sha256; `hosted.url` is the only URL field. Shared synthetic cases live in
`test/fixtures/dashboard_catalog/catalog_cases.json`. A minimal hosted record is:

```json
{"id":"example-view","name":"Example view","kind":"hosted-view","hosted":{"url":"https://viewer.example-tailnet.ts.net:8444/demo/"}}
```

**Writers.** Only a server-verified live internal seat on a configured fleet host
may mutate hosted records, including records served by another fleet host.
Anonymous, operator-only, report-producer, external and scoped client principals
are refused; a claimed host string does not establish identity. The same rule
applies to direct catalog publication and deletion, including attempts to change
its content type. Replacing a complete existing catalog also requires the
caller to own its row. Other internal seats use the add/remove commands for
entry changes; attaching the catalog spec does not authorize full publication. This does not widen trusted executable-adapter publication
authority. Hosted-record commands cannot upload or authorize adapter code.

See [Dashboard commands](../services/agent-orch/README.md#dashboard-commands) for
add, replacement and removal syntax. Full-catalog editing controls built-in
membership/order/visibility and can restore `visible:true` on a hidden entry.
An eligible seat publishes a complete validated catalog with:

```sh
agent-orch asset publish --type dashboard-catalog --title "Dashboard catalog" \
  --content-file /path/to/catalog.json \
  --asset-id dashboard-catalog --spec-id pentacle__dashboard_catalog
```

**Retrieval.** Discovery makes `asset.list { spec_id: catalogSpecId }` and selects
only the row whose `asset_id` is exactly `dashboard-catalog` and whose
`content_type` is `dashboard-catalog`; similarly named assets are ignored.
Metadata includes the owner `stream_id` and the `producer`; the client then calls
`asset.get { stream_id: <listed stream_id>, asset_id, spec_id }` (the existing
operator-authenticated path). Unknown keys, invalid bounds, paths, hashes,
URLs, descriptors or duplicate ids reject the whole catalog. `requires.host_api`
above the client's `HOST_API = 2` is unsupported rather than malformed.

**Cache and failures.** The last validated catalog is cached per spec in memory
and `sessionStorage`. On transport/unavailable failure, cached boards may render
with both “Dashboard catalog unavailable: <reason>” and “catalog cached <age>”.
Without a good cache there are no catalog boards. Malformed or unsupported data
shows “Dashboard catalog unsupported/malformed: <reason> (catalog
<version|unknown>)”; it does not render the cached boards or evict the good cache.
A valid fetch replaces the cache atomically. Board failures show “Board failed
to load: <reason>” without breaking chat, the other boards, or app startup.

**Generic report boards.** A `report` board reads its namespace with one
bounded request `{ spec_id, asset_id_prefix, producer, sort: "asset_id_desc",
limit: W }`: the daemon applies the literal prefix and exact producer filters
and the byte-wise id sort before the limit, reading an index range so the scan
stops at `W` rows; a window needs `sort` and `limit` 1–400 and a spec-scoped
list. These are reader filters, not authorization. The id grammar is `^<prefix><key_format>(-r<rev_width digits>)?$`
with all-zero revisions excluded (`report_id_grammar`); under it, byte order is
(key, revision) order. Synthetic retrieval fixtures F-A–F-E (foreign rows,
revisions, `-r09`/`-r10`, `-r9`/`-r00` errors, full window, empty) are in
`test/fixtures/dashboard_catalog/report_retrieval_cases.json`.

For each mount or explicit refresh, `W = min(4 * history_limit, 400)` and there
is exactly one list call, no pagination, and no report polling loop. An id in the
namespace that fails the grammar produces “unsupported asset id <id> in namespace
<prefix>” before any latest body is fetched. Zero rows produce “No <name> yet
(last checked <time>)”. A shorter-than-W result is complete; a full W-row window
is partial. The first returned raw id is latest, never a client sort by
`updated_at`. The history list holds up to `history_limit` distinct keys at their
highest revision. A partial result labels that first row “latest” only when
`writer_enforced` is true; otherwise “latest in loaded window”. If the full window
contains fewer distinct keys than requested, show “history truncated: K of up to
N loaded”. Titles substitute only `{key}` and `{rev}`. The selected body is fetched
with the metadata's `stream_id` and rendered by the existing generic `renderAsset`.

**Web adapters and hosted views.** Web adapters load libraries in catalog order,
then the board's CSS, then its script. Every tag's URL is exactly
`/dashboards/private/<catalog_version>/<path>` using the fetched version; every
tag carries `integrity="sha256-<base64 of the 32-byte digest>"` and
`crossorigin="anonymous"`. Loading waits for each tag's load/error event. The
script must register the same declared id in `window.DASHBOARDS`; missing/wrong
registration, load failures and SRI failures produce a board error. A listed
file's 404 is reported as “catalog files for version <X> not installed”.

A hosted view uses the generic hosted panel with its catalog ID, name and URL,
subject to [URL and web admission](#hosted-url-and-web-admission). It has no
trusted-adapter mount context or Pentacle actions.

**Private files (web host).** `dashboards.catalogRoot` names a directory of
version directories `<catalogRoot>/<catalog_version>/` (each with its own
`catalog.json` and `web/` files, never edited after creation). The host serves
`/dashboards/private/<catalog_version>/<path>` only after authentication, only
for paths listed in that version's `catalog.json`, only beneath the version
directory's realpath, and only when the bytes match the listed sha256;
everything else is `404`, with `cache-control: no-store`. A new version
directory is served without a host restart, side by side with older ones.
`catalogRoot` never reaches the renderer.

**Host adapter context.** The shell mounts an adapter with
`{ config, household, assistant, actions }`. Its registered `actions` metadata
must come from the catalog loader's validated descriptor; adapter-authored
claims are not authority. The mount-context seam reads that metadata, while
catalog loading and validation remain the loader's responsibility. Missing or
malformed metadata grants no actions.

- `household` is `{ selectors, store }` only with the `household` capability,
  otherwise `undefined`. The host configures the shared in-memory store once at
  startup. Adapters use its read/mutation methods and never reconfigure it; no
  raw command callback is exposed in the context. Reads use `load(month)` and
  `refresh()`; mutations use `addItem`, `checkItem`, `removeItem`, `addEvent` and
  `removeEvent`, preserving the shared undo/readback/month-lock behavior.
- `assistant` is provided only with `assistantState`. It is resolved once per
  mount from the protected assistant session as `{ name, hostId, sigilMarkup }`,
  or `null` when there is no such session. The callable
  `sigilMarkup(label, size)` returns the host's assistant sigil HTML. Without
  the capability, `assistant` is `undefined`.
- `actions` always contains exactly the async `assetList(params)`,
  `assetGet(params)`, `lanes()` and `navigate(params)` functions. An allowed
  asset call returns the existing bridge's daemon reply and preserves rejection
  behavior. A disallowed call logs a warning and resolves
  `{ ok: false, error: 'action_not_allowed' }` without contacting the bridge or
  the host. An unavailable asset bridge method is denied the same way.
  `household` and `assistantState` are context gates, not additional callable
  members of `actions`.
- `lanes()` resolves `{ ok: true, inventory }`, a deep-frozen copy of the
  host's work-lanes projection (`lanes`, `counts`, `truncated`, `generated_at`,
  `work_index`; each lane keeps the wire fields including `progress` with
  `members` and `open_estimate_h`, plus `tap`: `open_chat`, `history` or
  `unavailable`). It is read-only and never contacts the daemon. Before the
  first lane frame it resolves `{ ok: false, error: 'lanes_unavailable' }`.
  Poll it from the board's `pollFn`; `lanes.length` can be below `counts.open`
  when `truncated` is true.
- `navigate({ lane_id })` switches to Chats and opens only that lane's
  daemon-resolved chat through the sidebar lane path: the open chat, a read-only
  history slot at the lane's generation, or the explicit unavailable card. It
  resolves `{ ok: true, action }`. Any other input shape is
  `navigate_invalid`, a lane not in the projection is `unknown_lane`, and an
  open chat missing from this window is `chat_not_available`. It never opens a
  stream id, the assistant chat or another generation in place of the lane's chat.

Mounting itself does not load household data; the shell's initial poll owns
that read. The context seam does not load or register a private adapter by
itself, and it does not replace catalog validation. When `assistant` is `null`,
show no lamp and leave label text unchanged.

The allowlist is an API convention, not a sandbox. Catalog adapter scripts run in
the page and can access its existing globals/bridges; install only trusted code.
SRI verifies the pinned bytes, not whether that code is safe.

**Release.** Ship compatible readers before an API-2 catalog. Install each
immutable adapter version directory and verify its hashes and authenticated
serving route before publishing the catalog. Before a complete package publish,
read the latest catalog and carry forward hosted additions, array order and
visibility; retain the complete preimage and verify the resulting union. Use the
existing owner-coordinated serial publication path. A hosted-record edit leaves
`package`, `catalog_version`, libraries and unrelated records unchanged; it does
not create a new immutable adapter package. Coordinate catalog/client/profile
rollback using retained preimages and installed version directories. Unsetting
`catalogSpecId` disables catalog retrieval, not a switch to a separate list.

## Validation

In [Pentacle Web](https://github.com/HJK6/pentacle-web), follow the
[development instructions](https://github.com/HJK6/pentacle-web#development)
to build and test with the pinned daemon. Run
`node test/e2e/web_gate.js /absolute/path/to/pinned-daemon --scenario real-page-dashboard-catalog`
for the browser check. Catalog, visibility, hosted
panel and auth tests cover the shared fixtures, mixed ordering, URL policy and
server-derived mode. Browser coverage must include fresh and cached catalogs:
identity opens permitted URLs; token/unknown mode produces no hosted navigation,
iframe URL assignment or opener call. Include identity-to-token/unknown
reload/reconnect and invalidated asynchronous decisions.

The `real-page-dashboard-catalog` scenario exercises catalog discovery, report retrieval,
versioned adapter files/SRI, hosted navigation and preserved chat state. Adapter
unit tests use synthetic frame events and timers; they do not establish browser
isolation or deployed app rendering. Use the hermetic gate, never production,
for synthetic fixtures; report browser startup failures as NOT RUN.

For private-package gate fixtures only, `PENTACLE_TEST_CATALOG_ROOT` supplies
version directories whose `catalog.json` files are published verbatim.
`PENTACLE_TEST_CATALOG_REPORT_ROWS` optionally supplies synthetic report assets
as `[{ "spec_id", "producer", "asset_ids": [...] }]`. These affect only the gate's
scratch profile, never host defaults; the fixture spec is
`example__dashboard_catalog`.

List items expose `data-dashboard-id`; `#dashboard-content` exposes
`data-catalog-version`. Board state uses `data-board-state`, including
`loading`, `ready`, `empty`, `partial`, `error`, `unsupported` and `unavailable`.
Catalog/report cards retain the `dashboard-catalog-error`,
`dashboard-catalog-unavailable`, `dashboard-board-error`,
`dashboard-board-unsupported`, `dashboard-report-latest`, `dashboard-report-list`,
`dashboard-report-truncated` and `dashboard-report-empty` test IDs.
