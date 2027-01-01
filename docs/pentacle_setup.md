# Pentacle web client topology

The supported desktop experience is Pentacle's web client in a browser or
installed as a PWA. The web host serves the renderer and connects to
the separately configured chat daemon, which owns agent processes and session
working directories.

## Local setup

To install Pentacle, follow the [quick start](../README.md#quick-start). For a
scratch daemon with disposable state, follow [developer onboarding](developer_onboarding.md).
When the web host prints `[desktop] service listening`, open the address from
your host descriptor. The quick start uses `http://127.0.0.1:7795`. For a shared
HTTPS deployment, use the [web host guide](https://github.com/HJK6/pentacle-web#start-a-local-host)
and its authentication requirements.

## BRANDING

Use the shipped artwork and palette or customize them in the
[Pentacle Web checkout](https://github.com/HJK6/pentacle-web) at the commit in `releases/web.commit`.
Run the branding commands below from that checkout. The host profile
controls connections and host identity.

### Bring your own logo

Use the mobile source and generator described in [branding](branding.md). The browser
favicon, home-screen icon and installed PWA icons are separate assets; replace
all of them for consistent branding.

| File under `renderer/assets/` | Size | Use |
| --- | --- | --- |
| `favicon.<sha256>.png` | 64 × 64 | Browser favicon |
| `favicon-180.<sha256>.png` | 180 × 180 | Apple touch icon |
| `icon-192.<sha256>.png`, `icon-512.<sha256>.png` | 192 × 192, 512 × 512 | PWA icons |
| `icon-maskable-192.<sha256>.png`, `icon-maskable-512.<sha256>.png` | 192 × 192, 512 × 512 | Maskable PWA icons |

Use square PNGs. Ordinary icons may have transparency; maskable icons should
have a full background with the important artwork inside the central safe
area, so a platform's crop preserves it. `renderer/next/index.html` references the
favicon and touch icon; `renderer/manifest.webmanifest` references the PWA
icons. When changing PWA artwork, put the first 12 characters of the new PNG's
SHA256 in its filename and update the manifest URL. Chrome can skip downloading
icons when manifest metadata is unchanged, even if the bytes at the old URL
changed. Keep the app identity and start URL unchanged. The manifest's `name`,
`short_name`, `background_color` and `theme_color`, and the HTML `theme-color`
meta tag, control installation labels and browser chrome separately from UI
colors. These assets do not replace host sigils or provider badges.
### Bring your own colors

Edit the theme tokens at the start of `renderer/next/style.css`. Check
the controls and text contrast in each theme. Host labels and colors come
from the [web configuration](desktop_config.md#hosts-and-identity).

After replacing artwork or editing tokens, run `npm run build:web`, then restart
your web host as usual (`node server --config /absolute/path/to/host.json`).
The host serves a frozen snapshot from startup, so rebuilding without restarting
a running host keeps the old branding. Reload the page and verify the primary
controls and favicon. Choose dark/light
in Settings to inspect both palettes. The build copies assets/CSS and bundles
the token source; editing `renderer/dist/web/` directly is temporary. An already
installed PWA may retain old icon resources even when a fresh browser tab shows
the new artwork. First close/reopen that app and inspect its icon and taskbar
pin. Confirm that the shortcut targets the browser app and the expected origin.

If the browser app retains the old icon, the bounded fallback is to remove and
reinstall only that app from the same origin and browser profile, leaving any
option to delete site data unchecked, then replace only its stale taskbar pin.
Preserve the existing shortcut/icon resources and profile data first. Verify the
new installation's app identity, selected icon resource, visible window and pin;
record whether close/reopen refreshed automatically or reinstall was needed.
Do not clear all browser data or the global Windows icon cache. This is a
platform-dependent fallback, not a promise of automatic installed-icon refresh.

### Start from or reset to the shipped defaults

Before customizing, record `git rev-parse HEAD` as your defaults commit and
copy any existing custom artwork somewhere safe. To reset only branding,
restore the files you changed from that commit, for example:

```sh
git restore --source=<defaults-commit> -- renderer/assets/mobile-launcher-source.png renderer/assets/mobile-adaptive-source.png renderer/assets/mobile-icon-sources.json
python3 scripts/generate_web_icons.py
npm run build:web
```

Include the other icons, `renderer/next/index.html`,
`renderer/manifest.webmanifest` and `renderer/next/style.css` in that restore
only if you changed them. This discards edits in the named files, so save any
other changes there first. Restart the web host, reload, verify the original logo and colors, and
reinstall an installed PWA if its icon is still cached. Leaving the source
files unchanged uses our defaults from the outset.

## Host profiles and terminals

Follow [Start a local host](https://github.com/HJK6/pentacle-web#start-a-local-host) in the Web checkout.
Keep the descriptor, data-only profile, login secret and separate daemon
credential outside both checkouts. Validate the descriptor before starting
the host.

The web host talks to the daemon over its configured WebSocket URL. The daemon
creates sessions and runs providers; the web profile maps daemon host IDs to
terminal transports. See
[web host profiles](https://github.com/HJK6/pentacle-web/blob/main/docs/configuration.md#connection-and-terminal-transport)
and [daemon setup](../services/chat-stream-v2/README.md) before adding remote
machines. A display label alone does not configure a terminal transport.

## Live seats per commissioner

The daemon allows each ordinary commissioner 16 live seats across hosts, providers,
accounts and visibility settings. A seat stays charged while its session is open
or its spawn reservation still holds. Reporting done leaves an open seat charged.
A confirmed close or safe reservation settlement frees its slot. The charge follows
the recorded commissioner through reparenting and restart. Direct operators and
currently bound protected callers are exempt from refusal. So is the planner of
a [Home discussion](reference/thread-ledger.md): the operator's own idea counts
for the desk that opens it, and the desk's number of seats never blocks it.

Run `agent-orch spawn capacity` from the commissioning seat to see its count and
limit. Direct operators can use `agent-orch spawn capacity --commissioner HOST:SEAT`.
When a new spawn returns `commissioner_live_seat_limit`, wait for the count to fall
below the limit and retry with the same idempotency key.

Set `max_live_seats_per_commissioner` as a top-level nonnegative integer in the
deployment-local `services/_shared/spawn_defaults.local.json`. A valid edit applies
to new admissions without restarting the daemon. Zero turns off refusal and keeps
recording charges. Lowering the setting leaves existing seats open. During upgrade,
settle or safely expire legacy bare reservations whose commissioner is unknown
before turning on the ceiling. The count is rebuilt directly from the session and
reservation rows, with overlapping host and session names counted once.

The daemon logs refusals with the requested host, commissioner, count and limit.
The existing minute summary also logs `fleet_open_seats` and `daemon_cpu_pct`.
One saturated core reads 100%. Compare windows with similar work as the seat
count changes.

## Choosing which models the picker offers

The New Chat model picker — on both the web client and the mobile app — offers,
per provider, the models the daemon advertises in its spawn catalog
(`spawn_catalog_get`). The shipped default advertises the full catalog. To narrow
the picker to the models your provider accounts actually expose, set an
`available_models` map in the deployment-local, **never-committed**
`services/_shared/spawn_defaults.local.json` (it sits beside `spawn_defaults.json`
and is git-ignored):

```json
{
  "schema_version": 1,
  "available_models": {
    "claude": ["claude-opus-5-6", "claude-sonnet-5-6", "claude-fable-5-2"],
    "codex":  ["gpt-6-luna", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.3-astra"]
  }
}
```

- **Per provider, canonical ids.** Keys are providers (`claude`, `codex`); each
  value is a non-empty list of canonical model ids drawn from the catalog (see
  `agent-orch models`). An unknown provider or id fails the config closed rather
  than silently dropping it.
- **List order is display order.** The picker shows each provider's models in the
  order you list them, on web and mobile alike. Omit a model to hide it.
- **Display-only.** Narrowing affects only the New Chat picker. The full catalog
  stays authoritative for everything else: existing seats, explicit launches by
  full id, aliases, handoffs and the configured spawn defaults all keep working
  against models you have hidden — so hiding a model never breaks a running seat
  or a spawn default.
- **Newer generations replace their twins here.** When a newer model (say
  `gpt-6.1-terra`) is launchable on your accounts, list it and drop its older
  twin; keep the older one (as `gpt-6-luna` today) until its successor answers.
  Deploy the code whose catalog knows the new id before listing it, since an
  unknown id fails the config closed.
- **Omit the key for the default.** With no `available_models` (the shipped
  state), the full catalog is offered.
- **Applies after a daemon restart.** The daemon caches the policy for its
  process lifetime, so repin/restart the daemon to pick up an edit.

Each user or installation owns its own `spawn_defaults.local.json`, so different
deployments present different picker lists from the same public code.

## Web client controls

Use the [workspace guide](WEB_NEXT.md) for chat and terminal controls,
pane placement, updates and microphone selection. The [web host](https://github.com/HJK6/pentacle-web#start-a-local-host)
handles the browser connection. The daemon supplies the session inventory.

## Verification

| Symptom | First check |
|---|---|
| No conversations appear | Check the WebSocket URL and `agent-orch list`. |
| The assistant shows as separate backend sessions | Check the assistant configuration and access on the daemon. Web requests the configured assistant automatically. |
| Terminal attach fails | Check the selected host ID and its configured tmux transport. |
| Local daemon exits | Run the daemon command directly and inspect its startup error. |

### Single-machine appearance

A chat header shows the host mark when more than one machine is known.
Use [host identities](desktop_config.md#hosts-and-identity) to check labels and routing.
