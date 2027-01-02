# Design library

The **Design** dashboard shows live HTML/UI designs from a private,
local design library. Views with prepared documents appear; screenshots and
recorded videos remain archived assets and are never viewer content. A live view
need not contain clickable interactions. Mobile previews use their recorded phone
viewport and fit narrower containers while preserving its proportions.

Prototype opens the selected live design by default. Flow overview renders the
workspace's views together in a horizontal scrolling region at their declared
viewport sizes. Both use the same opaque sandbox and authenticated document API.
Use these existing per-view fields to publish a workspace:

- `group`: shared workspace label.
- `variant: "prototype"`: the navigable prototype entry.
- `variant: "flow-01"`, `"flow-02"`, etc.: ordered live overview entries. The
  positive numeric suffix determines order; equal numbers sort by view ID.
- `title`: view label; `surface`: `mobile` or `web`; `viewport`: width/height in
  CSS pixels. Each entry has its own prepared HTML document.

Multiple prototypes per project or workspace are supported. Untagged prepared
views remain selectable. A workspace with only flow entries uses its first flow
view as the default; when no flow entries exist, its live views form the overview.
Grouping never crosses project or revision boundaries. Polling preserves running
frames; switching selection, mode or revision disposes the previous previews.

Claude Design remains the design source of truth until a separate parity
cutover. Importing a page never approves it. The library contains mirrors and
local candidates; approval labels require an explicit evidence pointer.

Set `dashboards.designLibraryRoot` in the web host's private profile, or set
`PENTACLE_DESIGN_LIBRARY_ROOT`. This directory is never a public Git payload.
The setting stays server-side. The existing token-cookie or Tailscale proxy
authentication applies to every gallery, catalog, document and media request.

## Format and import

Supply a directory containing `drop.json` and `payload/`, or a ZIP containing
that same layout. `drop.json` uses schema `design-drop.v1`:

```json
{
  "schema": "design-drop.v1",
  "project_id": "example",
  "title": "Example",
  "source_kind": "local",
  "source_id": "example-design",
  "source_revision": "revision-1",
  "exported_at": "2026-01-01T00:00:00Z",
  "exporter": "project owner",
  "complete": true,
  "missing_paths": [],
  "files": [{"path":"index.html","sha256":"<64 lowercase hex>","size":123}],
  "views": [{"id":"home","title":"Home","entry":"index.html","surface":"web","viewport":{"width":1440,"height":900},"approval_ref":null}],
  "flows": []
}
```

`source_kind` is `local`, `claude-design` or `claude-artifact`. Supply
`source_id` and/or `source_url`; use explicit `unknown` when the source revision
is unavailable. Preserve source curation documents, archive/duplicate labels
and original inventory. `group`, `variant`, `ready_selector` and an optional
`fallback` image path can be supplied per view. A fallback describes an actual
retained reference; do not substitute an unrelated image.

Flows have a stable `id`, `title`, `entry`, `view_ids`, `viewport` and explicit
ordered `steps`. Each step has a `name` and `action`: `click`, `fill`, `assert`
or `wait`. Browser selectors are Playwright selectors. Assert steps wait for
visibility and optionally check `text` or `attribute`/`value`; fill requires
`value`; waits specify `ms` up to 5000. Include state assertions after navigation
and name every state to capture. Flows are curated, never inferred from filenames.

Unknown schemas, traversal, absolute/backslash paths, symlinks, duplicate or
case-colliding paths, unlisted files, digest/size mismatches and unsupported
source file types fail import. Limits are 10,000 files, 512 MiB expanded total,
64 MiB per source file and 32 MiB per prepared document. Source JavaScript and
JSX are inert originals until the curated preparation/capture process; exported
instructions, package scripts and editor runtimes are never executed.

## Design boards

Add optional `designs` to the drop to show screens together in Design. Each
design has a stable project-local `id`, a `title` and ordered `nodes`.
This board shows the Delivery states and Retry flow. The screen IDs refer to
entries in the drop's `views`.

```json
{
  "id": "delivery",
  "title": "Delivery states and Retry",
  "nodes": [
    {"type":"screen", "view":"prototype", "x":0, "y":0},
    {"type":"section", "title":"Today", "x":-160, "y":1300, "w":1760, "h":1380},
    {"type":"screen", "view":"today", "x":0, "y":1600},
    {"type":"section", "title":"Proposal", "x":1840, "y":-300, "w":6040, "h":2980},
    {"type":"screen", "view":"sending", "x":2000, "y":0},
    {"type":"screen", "view":"checking", "x":4140, "y":0},
    {"type":"screen", "view":"sent", "x":6280, "y":0},
    {"type":"note", "text":"When delivery cannot be confirmed, offer Retry.", "x":2000, "y":1600, "w":1440},
    {"type":"screen", "view":"failed", "x":4140, "y":1600},
    {"type":"screen", "view":"retrying", "x":6280, "y":1600},
    {"type":"arrow", "from":"sending", "to":"checking", "label":"Wait for a reply"},
    {"type":"arrow", "from":"checking", "to":"sent", "label":"Delivered"},
    {"type":"arrow", "from":"checking", "to":"failed", "label":"Could not deliver"},
    {"type":"arrow", "from":"failed", "to":"retrying", "label":"Choose Retry"},
    {"type":"arrow", "from":"retrying", "to":"sent", "label":"Delivered"}
  ]
}
```

Screen order in `nodes` controls stepping. A screen inherits the view's title
unless the node supplies one, and always uses the view's viewport size. Use
`variant: "prototype"` on a view to mark it as a prototype. Put the prototype
first, use one section for each part of the flow, label actions with what the
person does, and keep notes to a sentence or two.

Coordinates and positive dimensions are integer pixels at 100% zoom, bounded
by 100,000. Notes contain up to 400 characters. Arrows connect two screen IDs
in the same design. A view goes on at most one board. Give a screen both
coordinates or omit both. Unplaced screens start after the placed nodes, with
prototypes first and the rest in rows of four, or five for phone-only rows.

Sections are also how a large board reads on a phone: on the phone layout Design
opens a board of more than 24 screens and at least two sections as a list of
its sections, and a screen in no section is reached only through Whole board
(see [WEB_NEXT.md](WEB_NEXT.md)). A design review opens as a set of its screens,
addressed `/next/design/<project>/<board>?set=<view>,<view>`.

Comments on a review are pinned to points of its screens' recorded pictures, or
made on the whole design, and live in the review's comment store, not in the
library: the store is the record and the answer's `<n> comments` is a summary.
Read them with `agent-orch asset comments design-review-<question_id>` from the
asking seat or the seat that received the answer; each prints its screen, pin,
anchor (`x`, `y` from 0 to 1 from the picture's top left) and text. They belong
to one revision and never move to a newer one. After a rollback of the daemon an
older recovery drill reports them as unreferenced; that finding is expected and
they must not be cleaned up. See
[typed question cards](typed_question_cards.md#design-review-comments).

Views left out of explicit boards still appear in Design. Each legacy group
becomes a board, and views without a group share a board named after the
project. Derived IDs use `group-` plus the SHA-256 of the exact group name,
or `ungrouped-` plus the SHA-256 of the project ID. Use explicit IDs when a
board title should be editable without changing the address. Project, design
and view IDs form stable addresses. Changing an ID breaks existing links to it.

Check a drop in place before import. The command prints resolved boards and
warnings for overlapping screens or mixed placed and unplaced screens. An
invalid board exits nonzero with the affected design and node.

```sh
node scripts/design-library.cjs board --drop /private/design-drop
```

## Theme styles for mock-ups

Start with the actual components, icons and font files. Generate CSS for the
view's surface and include it in the offline payload before reindexing.

```sh
node lib/design_styles.cjs pentacle mobile > "$DROP/payload/roles.css"
```

```html
<html data-theme="cosmic">
  <head><link rel="stylesheet" href="roles.css"></head>
  <body>
    <h1 data-design-role="title">Configure agent</h1>
    <p data-design-role="body">Choose a model</p>
    <button data-design-role="button">Start agent</button>
  </body>
</html>
```

Changing `data-theme` on the root switches the same text between `dark`,
`light` and `cosmic`. Load the custom fonts with local `@font-face` rules.
Tag the relevant text in the existing controls. On Web these roles follow
`.card-title`, `body` and `.start` in the [Web stylesheet](https://github.com/HJK6/pentacle-web/blob/main/renderer/next/style.css).
On mobile they follow the Summon sheet title, shared body scale in Rajdhani
medium and the sheet's submit text, including its actual ink colour.

Projects named `pentacle` or starting with `pentacle-` share these definitions.
Other projects can opt in with a writer-owned `lib/design_styles/<project>.json`.
Use the surface, theme and role as keys, for example
`{"web":{"paper":{"body":{"font":"serif","size":16,"color":"#112233"}}}}`.
Keep the source outside the submitted mock. Regenerate the text roles for the client that
changed and review the diff. The Web gate checks the roles against the pinned
stylesheet. The writer uses only the saved roles and runs without either client.

```sh
node scripts/design-web-styles.cjs "$WEB_REPO" "$(cat releases/web.commit)" > web-styles.tmp &&
  mv web-styles.tmp lib/design_web.json
node scripts/design-mobile-styles.cjs "$MOBILE_REPO" "$REVISION" > mobile-styles.tmp &&
  mv mobile-styles.tmp lib/design_mobile.json
```

Publish measures the initially visible text in tagged parts, including nested
labels. The first discrepancy names the screen and what to fix. A new screen
with visible text needs at least one tagged part. If the selected screen has
tags in its saved markup, keep at least one visible role in edits that show text.
Reselecting a retained revision through publish uses the
same comparison with the current selection. Explicit rollback and reading
older boards are unchanged. Direct writers use
`await library.publishCheckedRevision({dir, library: root})` after finalizing.

Check `parity.warnings` in the publish result. An older unmarked screen can
still be edited. An edit can also lose tags that a script added at runtime.
In either case, if visible text has no visible role, name the affected screen
and copy its warning verbatim into the review question.

> Not checked: this screen has no design parts marked

Mark the parts and publish again before describing the design as a match.
The parity counts cover layout. Reusing an unchanged screen carries forward
its previous review status and gives no new evidence of a style match.

Before sharing, compare the mock beside a current app capture from the phone
release walk or Web gate at the same size, theme and state. Refresh a stale
capture. Check spacing, symbols and the steps through the interaction by eye.
The style check covers the initial screen and does not replay the flow.

## Prepare and publish

Install the repository development dependencies and Playwright's recording
helper (`npx playwright install ffmpeg`). System `ffmpeg` / `ffprobe` must be
installed. `PENTACLE_CHROME`, `PENTACLE_FFMPEG`, `PENTACLE_FFPROBE` and
`PENTACLE_PYTHON` can name the provisioned executables.

Capture uses `PENTACLE_CHROME` when set; a browser named that way is not checked
against the pin. Otherwise it uses one pinned build,
Chrome for Testing 153.0.8010.12, from Playwright's browser cache. Install it
with `npx playwright@1.63.0 install chromium` (the repository's own Playwright
installs a different build). The version and SHA-256 are in
`lib/design_record.cjs` and are checked before use; only the macOS arm64 build
is recorded, so other hosts must set `PENTACLE_CHROME`. System Chrome is never
used by default: versions 158 and 159 crash during capture.
When changed screens need parity checks, the publisher also needs macOS with
Swift (`/usr/bin/swift`) and system WebKit/WKWebView. The browser uses its
sandbox; there are no certificate or harness bypass flags.

Use an owned staging directory **outside** the synchronized library:

```sh
node scripts/design-library.cjs publish \
  --drop /private/design-drop --staging /private/design-staging \
  --library /private/design-library --dependencies /private/dependencies.json \
  --out /private/design-evidence
```

`publish` imports immutable source, prepares documents, captures views, records
flows, checks horizontal content edges in Chrome and WKWebView, verifies
content hashes, installs an immutable revision and atomically selects it last.
The parity check measures new or changed prepared screens before selection; it
leaves a screen out only when the currently selected verified revision has the
same ID with the same prepared page bytes, viewport and ready selector.
For projects with style definitions the surface must also match. A new
recorder or browser alone compares nothing again. Reselecting an older revision
checks its changed screens first. A mismatch or failed check preserves current. Failed flows preserve current. Incomplete drops remain indexed
drafts and never select current. A complete drop with any `incomplete` view, from
a failed preparation or capture, is refused with that view's ID and reason, and
current is unchanged. A failed capture leaves any earlier picture file as it was
and is not reused from. A browser that cannot start, or goes away, stops the
recording at the first view. A flow that fails to record keeps no video, pictures
or generated reference from an earlier run, is marked `incomplete`, and is
refused the same way; a failed recording leaves the earlier files. A recording that
is cut off leaves the folder marked `recording`, which cannot be finalized: record
it again. An identical input with verified retained
output is reused. Tool/dependency/output changes produce a new revision.

Preparation runs for every view on every publish; it needs no browser. Only a
view whose prepared page changed is opened in the browser. Each captured view
stores `generated.capture_key`, the SHA-256 of its prepared page bytes, viewport,
ready selector, browser, recorder, launch arguments (`test/e2e/lib/chrome_launch.cjs`)
and Playwright version. Before opening a page, `publish` looks through the
project's retained complete, verified revisions, newest first, for a view with
the same key. It checks that revision's PNG against its manifest, copies it as
`screenshots/<view id>.png` and records `reused_from` (informational; the named
revision may be pruned later). Revisions written before keys existed are never
reused from. A new browser, recorder, launch argument or Playwright version
changes every key, so the next publish captures every view once. Flows are always
recorded. `verify` recomputes each stored key and refuses a mismatch.

Every view with a recorded PNG also gets a thumbnail,
`thumbnails/<view id>.webp`: the view's proportions at 640 px wide, or the
view's width when smaller (`thumbnailSize`), WebP encoded by a canvas in the
same pinned capture browser (`lib/design_thumbnail.cjs`). The manifest names
it in the view's `thumbnail` (`path`, `width`, `height`), apart from
`screenshots`. It is part of the inventory and the revision identity, and
`verify` refuses one that is missing, altered, outside the size rule or listed
as a screenshot; once `profile.thumbnail` is set, every view with a PNG must
have one. The encoder, its quality and the thumbnailer's hash are recorded in
`profile.thumbnail`, which capture keys leave out: changing them remakes
thumbnails without capturing any view again. A thumbnail of the same PNG under
the same settings and browser is copied from a retained revision; otherwise it
is made from the PNG, so a view reused from a revision without thumbnails gets
one, and the same input gives the same bytes. Thumbnails are not part of a
board's fingerprint, so adding them moves no `changed_at`. Revisions written
before thumbnails verify and are served as they are; a web build without them
ignores the field. The median thumbnail of the 199 web views (1440 by 900) in
the library on 2026-12-15 was 11.9 KB (largest 30.4 KB), against a median PNG
of 134 KB.

The result carries `counts: {captured, reused}` for views (`reused` the
whole-revision flag stays separate), `thumbnails: {made, reused}` and
`timings_ms` per phase. A screen's preparation compiles each distinct script
once per publish.

For diagnosis, the same CLI exposes `import --drop --staging [--dependencies]`,
`prepare --dir`, `record --dir [--out]` and `verify --dir`. `record --library
--project --revision --out` re-records a retained prepared revision into a new
owned derivative directory; it does not rewrite or select a published revision.
The library defaults to `PENTACLE_DESIGN_LIBRARY_ROOT` or
`~/agent-workspace/design-library`. `verify --library --project` checks
the entire selected revision. Omitting project returns the verified catalog.

`parity --library --project [--revision]` or `parity --dir` measures every
prepared screen of the selected, named, staged or finished revision and does not
stop at a difference. It needs both engines and changes neither the library nor
the folder. The result carries `revision_id` (null for a staged folder), `views`,
`measured`, `differing` and `failed`. Each differing screen has its `id`,
`viewport`, the `first` difference in the words of a refused publish, the number
of `edges` (elements whose left or right edge differs, or that only one engine
lays out) and `max_px`, null when no element found in both differs. `failed`
names the screens that could not be measured, with the error. Differences exit 0;
only a run that could not take place exits nonzero.

Preparation performs no downloads. A private dependency profile supplies
`assets`, keyed by exact public URL. Each asset requires a local `path`,
`sha256`, `version`, `license` and `content_type`; reviewed React/ReactDOM UMD
assets additionally set `trusted_script: true`. Fetch exact public dependencies
once during authorized preparation, record their bytes/licenses, then prepare
offline. CSS font/image references must also be pinned. Babel's known standalone
runtime is removed; esbuild compiles JSX before viewing.

Optional `adapters` replace a specific source script's bytes with a reviewed
deterministic derivative. Each names `path`, original `sha256`, `replacement`,
`reason`, `review_ref` and `mocked`. A stale hash refuses the adapter. Originals
stay untouched. Saved canvas state can be embedded; persistence/export operations
remain unsupported and labelled. Unmocked Claude calls and unsupported network,
navigation or dynamic loading operations refuse interactive preparation.

Each prepared document has restrictive CSP and fresh in-memory local/session
storage implementing `getItem`, `setItem`, `removeItem`, `clear`, `key`, `length`
and string coercion. The parent obtains it through authenticated JSON and uses
`iframe.srcdoc`, `sandbox="allow-scripts"` and `referrerpolicy="no-referrer"`.
There is no same-origin privilege, parent bridge, persistent editor or Claude
shim. Prototype messages are ignored. Storage resets on reload. This curated
preparation plus actual-browser zero-request proof is the offline boundary;
an opaque iframe alone is not an OS network airgap for arbitrary JavaScript.

Compatibility is per view: `offline-interactive`,
`offline-with-mocks/limitations`, `screenshot/video-only` or `incomplete`, with
an exact reason and available fallback. Browser capture waits for named ready
conditions, fonts and decoded images. Flows retain WebM plus H.264/yuv420p MP4
with faststart, named state PNGs, browser/tool/viewport/flow identities and
ffprobe metadata. State assertions and distinct sampled video frames are
required; nonzero bytes alone do not pass.

## Editing, sync and rollback

```text
projects/<project>/revisions/<revision>/
  source/ prepared/ screenshots/ videos/ manifest.json
projects/<project>/current.json
projects/<project>/history/<pointer-preimage>.json
```

By default, `publish` writes plain `design-library.v1` pages. After the reader
and recovery checks below, add `--storage shared-data.v1` to a publication
to enable compaction. The writer finishes recording and making thumbnails
before it factors repeated base64 data URL payloads of at least 4,096 encoded
bytes. It matches the exact payload across all views in this revision, including
repetitions on one page. Unique payloads, smaller values and data URLs with
MIME parameters stay inline. Reserve staging space for the full prepared pages
alongside the source and recordings.

Revisions with shared data use `design-library.v2`. In either manifest,
`input_id` identifies normalized source inventory, view and flow definitions
and the preparation profile. `revision_id` hashes
the final canonical source/prepared/generated inventory and metadata, excluding
its own identity/import timestamps and generated self-references. Generated
bindings identify their containing revision. Files and outputs are hash-checked
before exposure; raw HTML/JS and arbitrary paths have no public file route.

The writer includes `profile.storage` in the input identity before it looks
for a verified match. Compact revisions require `shared-data.v1`. Switching
from plain to compact therefore runs preparation again while allowing reuse
of matching captures and thumbnails. If nothing repeats, the result is a
v1 revision with the requested storage marker. A later compact run rechecks
those pages for repeats before reusing it. Default publication only reuses
verified v1 revisions without a storage marker.

In a compact revision, a page can refer to repeated inline base64 payloads
stored in `prepared/shared/<sha256>.b64`. The physical inventory covers
the files on disk. The manifest's `documents` entry for each compact page
contains its complete HTML digest and ordered pairs of byte offset in the
stored page and payload digest. The verifier checks the complete expansion
budget before restoring the first page. Each page is limited to 32 MiB and
all prepared HTML to 512 MiB. The expanded source and the complete stored
revision including its manifest each have an independent 512 MiB limit.

The web worker and command-line verifier use the same checks. Both document
routes restore the full bytes and check all components on every read. Capture
keys and public hash URLs refer to complete HTML. Board history continues to
use the content digest taken before adding navigation. Recording a retained
revision verifies a private copy and restores its pages before running the
recorder. The derivative stays plain. Allow temporary space for that expansion.
A compact revision can fit the 512 MiB limit on a complete stored revision
while its plain form does not. Recording it again is then refused when the
derivative is finalized (`expanded drop limit exceeded`). In that case export
its source, reduce it if needed, and publish it with `--storage shared-data.v1`.
The publication checks the limit after compaction and can reuse matching
captures.

Before enabling any compact output, verify both formats on every reader,
including the web server, preview and review-card tools and nightly maintenance.
Check the nightly decision with `prune --all-projects` in preview mode. Verify
the actual retained plain predecessor just before switching. Recheck it before
using it for rollback. Stop if any required reader, recovery build or selection
is unavailable. To roll back, suspend compact publications, verify the retained
plain target with `verify --library … --project … --revision …` and run
`rollback` with those same arguments. Omit the storage option when resuming
plain publication. Keep dual-schema builds for automatic recovery and manual
rollback while any compact revisions remain. Check both revision and hash
links to a retained compact page after switching. Retention rules still apply.

Keep one project writer. On each execution host, export the selected revision
into an unsynced task workspace, edit that writable copy, refresh its file list
and send the candidate to that writer through existing authenticated SSH. The
writer runs the full publish operation. Do not edit a synchronized immutable
revision.

```sh
node scripts/design-library.cjs export --library /private/design-library \
  --project example --out /private/design-edit
# edit /private/design-edit/payload, then
node scripts/design-library.cjs reindex --drop /private/design-edit
node scripts/design-library.cjs publish --drop /private/design-edit \
  --dependencies /private/design-edit/dependencies.json \
  --staging /private/design-staging --library /private/design-library
```

`export` writes `drop.json` from the revision's provenance, a writable `payload/`
from its `source/` and `dependencies.json` (pinned assets and reviewed adapters
with their replacement text) beside it. It refuses an existing `--out` and checks
that every pinned asset's recorded cache file exists on this host with its
recorded SHA-256, failing with the asset's URL otherwise: revisions do not store
asset bytes. Publishing an unedited export reproduces the selected `input_id`.
`reindex --drop` rewrites only the `files` list (path, SHA-256, size) from
`payload/`.

## Board dates and pruning

`publish` records `design_changes` in the revision's manifest: for each board,
its fingerprint and `changed_at`. A board whose fingerprint matches the revision
that was selected keeps that revision's date; any other board gets the new
revision's `imported_at`. The dates are part of the revision identity, so
removing old revisions cannot move them and a rollback shows the dates recorded
in the revision it selects. `record --library` and plain `finalize` record none.
A revision written before this field is read the earlier way, deriving each date
from whichever ancestors are still retained; after pruning such a kept rollback
target can show later dates than it did before. That holds only until a project
has enough verified revisions from this tool to fill its history.

```sh
node scripts/design-library.cjs prune --library /private/design-library --project example
node scripts/design-library.cjs prune --library /private/design-library --all-projects
```

Both commands preview the changes. Inspect the history, review originals,
review iterations, removal reasons and bytes before adding `--apply yes`.
The all-projects form prints one JSON line per project and continues after
a refusal. Only the writer should apply a prune. It moves removed revisions
to `.design-library-pruned/` outside the sync tree and deletes them there.
History pointers stay. A rollback cannot restore deleted files.

Each project keeps the **three most recent distinct selections** outside
review holds. The selected revision always stays. The order comes from the
timestamped history pointers followed by `current.json`. For A, B, C, a
rollback to A and a publish of D, history keeps D, A and C. Only complete,
verified revisions that have been selected can be removed. Drafts, damaged
and never-selected revisions stay. A sync conflict, an unverified selection
or missing board change dates prevents pruning.

A design review also protects the selection immediately before the first
reviewed revision and the three latest distinct reviewed revisions across
all active boards in this project. Those holds use no history slots. The
original follows the selection in effect at the first ask, including any
rollback. An unreadable predecessor gives no original. Ask promptly after
publishing. A hold cannot recover a revision already pruned.

Approval ends a board's review. Feedback, dismissal and expiry leave 72 hours
after the last ask or closure to continue. An open question, including one
in Later, keeps the run active. Only asks from the last 30 days participate.
Report reviews are separate. Each prune reads `agent-orch prompt list --limit
2000` once with a ten-second timeout. A failed read, malformed design review
or full page that does not reach beyond 34 days refuses pruning. Held
questions do not count toward that limit.

`publish` applies the rule after verifying a new selection. A reused or
incomplete publish leaves cleanup to the next run. A refusal appears in
`pruned.refused` and leaves the publish successful. Both commands allow
`--keep 2`. Larger counts than three and `--keep all` are capped at three
and report `keep_lowered: true` in the prune result. Only a manual
single-project `prune` accepts `--ignore-reviews yes`. This bypasses the
read and all holds, so check the preview first. Use a copy for publish trials.

The writer runs `prune --all-projects --apply yes` nightly at 09:30 UTC.
The [launchd template](../scripts/com.pentacle.design-library-prune.plist)
uses the two possible Central local hours and checks UTC before running.
For another time zone adjust the local triggers. Substitute the absolute
checkout, home and library paths and check the executable search path.
Validate the rendered file with `plutil -lint` and preview all projects
with the same environment before enabling the agent. Check
`~/Library/Logs/design-library-prune.log` and run `verify` for each project
after the first night. To stop automatic cleanup, unload the agent and
restore the previous writer scripts. Removed revisions remain deleted.

Reuse a dedicated Syncthing folder for this library: publisher send-only,
reader peers receive-only. Install immutable bytes first and `current.json`
last. Every web process verifies every retained revision and all its hashes,
the selection first, and shows its previous verified selection while a newer
one arrives.
Temporary/conflict files are ignored and conflicts are reported, never resolved
by automatically picking a copy. A cold process has no unverified fallback.

After publication, run `verify --library --project` on every connected host and
compare selected revision hashes. Healthy peers target convergence within two
minutes. An offline peer is explicitly pending; local verification does not
claim fleet availability. Preserve native Syncthing config preimages for folder
changes; rollback removes only the newly added folder configuration.

To restore an older verified complete revision:

```sh
node scripts/design-library.cjs rollback --library /private/design-library \
  --project example --revision <retained-revision-id>
```

The command preserves the previous pointer and atomically replaces current.
Only retained revisions can be selected; a pruned one cannot. A revision with an
`incomplete` view still verifies and stays readable, but cannot be selected again. Keep failed revisions/evidence. A web build/config rollback is separate from a
library pointer rollback; verify the actual authenticated browser journey after
both. Deploying the chat daemon does not activate a new web build.

## HTTP and checks

`GET /api/designs` returns the catalog; `GET /api/designs/<project>/<revision>`
returns verified retained revision metadata including resolved board geometry in `designs`; `GET /api/designs/<project>/<revision>/<item>`
returns item metadata and its prepared document when available. `GET`/`HEAD`
`/design-media/<project>/<revision>/<asset>` serves only manifest-allowlisted
PNG/JPEG/WebP/MP4 bytes with Range support. Authentication precedes all routes;
invalid IDs, hash mismatches, symlinks and unavailable revisions refuse serving.
Media uses bounded file streams for ranges; HEAD returns metadata without a
media body. Nested Syncthing temporary and conflict copies never become
canonical members, and conflicts remain visible. Source-relative Copy path is
an explicit agent action, never navigation.

Pictures and documents also have hash addresses:
`/design-media/<project>/sha256/<64 hex>.<png|webp|jpg|jpeg>` serves a
screenshot or thumbnail with that SHA-256 from any retained, verified revision
of the project, when the extension is the one of the manifest record with that
digest; its content type comes from that record and Range works as above.
`/api/designs/<project>/sha256/<64 hex>` returns `{"document": …}` for a
prepared document with that digest. A thumbnail has only its hash address. An
unknown, malformed or other project's hash, a wrong extension and a hash known
only from a revision not yet verified get the usual 404. The catalog names the
hashes: each view's `thumbnail` is `{path, width, height, sha256}` or null,
each screenshot record has `sha256`, and a view with a prepared document has
`document_sha256`. The viewer asks by hash when the catalog names it and by
revision otherwise, so a publish that changes one view makes a browser fetch
that view's pictures and document and nothing else.

Revision and hash addresses of pictures and documents, `design-preview`
included, are sent `cache-control: private, max-age=31536000, immutable`; their
bytes never change. The catalog and the two revision JSON routes are built by
server code and stay `no-store`. The catalog and documents by hash are sent
brotli (quality 6; the default 11 takes seconds on a large document) or gzip,
whichever the request prefers, with `vary: accept-encoding`; the
catalog's `ETag` is the hash of its uncompressed body under every encoding.
Every design route answers with `Server-Timing: designs;dur=<ms>`, the
handler's own time.

The web server keeps the library in memory (`lib/design_live_library.cjs`).
The catalog body, its `ETag` and compressed forms are built once per change and
kept, so a 304 or an unchanged catalog does no library work. Changes are
looked for off the request path: file events on the library's project,
revision and history folders start a scan at once, and a timer scans every 5 s
for anything they miss. A scan reads the project folders, each `current.json`,
the revision folders, the `history/` entries and conflict-named revision
folders. A revision that failed verification, usually one still arriving, is
tried again only by the timer, not on every file event. Every 60 s each verified revision is
snapshotted again and each project is walked for nested conflict copies, so a
conflict shows within 65 s. Verification hashes every file in a worker thread
(`lib/design_verify_worker.cjs`), never on the server's event loop: at a cold
start, when a revision arrives and when its snapshot changes, each project's
selection first. Until a revision verifies its addresses get 404, and a new or
changed selection shows the previous verified one, the last this process showed
or else the last in the selection history, with `sync: pending`. After a cold
start a project is listed `pending` with no manifest until its selection
verifies. Every served file, prepared documents included, is checked against
its verified identity, size and timestamps at the moment it is opened. The
profile's `dashboards.designLibraryPollMs` and `dashboards.designLibrarySweepMs`
change the 5 s and 60 s intervals; tests use them.

Pictures and documents of private designs now stay in the private browser
caches of the devices that open them (a browser or installed web app and the
phone app's web view) until those caches evict them, including after a prune.
Every route remains behind host authentication.

The catalog includes resolved `projects[].designs` with a `changed_at` per
board. The change date is the one recorded in the selected revision's
`design_changes`; a revision without it derives the date from board nodes and
their screens along the retained history. Send the last catalog `ETag` as `If-None-Match` to get a
bodyless 304 when the catalog is unchanged. The catalog remains private and
no-store. The Design viewer opts its live frame in by setting the frame name
from `lib/design_frame.cjs`. The prepared document then relays Escape and arrow
keys when focus is outside editable controls and the prototype has not handled
the key. Other viewers keep their normal keyboard behavior.

```sh
node scripts/run-tests.js test/design_library.test.js test/design_document_compat.test.js
PENTACLE_TEST_REAL_CHROME=1 node --test --test-name-pattern 'real encoder' test/design_library.test.js
node test/e2e/design_load_probe.cjs --url https://<web host> --out /private/load-evidence \
  --screen /next/design/<project>/<board>/<screen> --board /next/design/<project>/<board>
node test/e2e/design_library_probe.cjs --drop /private/design-drop \
  --dependencies /private/dependencies.json --out /private/probe-evidence
```

Build the [pinned Web checkout](developer_onboarding.md#5-run-the-web-client)
and run `node scripts/run-tests.js test/design_library_http.test.js` there
for the host HTTP tests.

Set `PENTACLE_TEST_DESIGN_DROP` to include a real private drop in the unit import
check.
Real-export capture/record evidence remains private. Mobile WebView integration,
iOS Safari and phone-network auth belong to the separate mobile delivery.

When showing a design in chat, use `agent-orch send-design-link` from the
library host. It attaches the selected revision's recorded PNG and links to
the current board or screen. Board links use the first screen's recorded PNG.
See [Send a Design link](../services/agent-orch/README.md#send-a-design-link)
for the request ID, front-desk form and explicit `--thread` destination.
