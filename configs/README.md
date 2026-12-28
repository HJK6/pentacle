# Web host profiles

Follow [Start a local host](https://github.com/HJK6/pentacle-web#start-a-local-host)
in the Web checkout at the revision named by `releases/web.commit`.
Keep endpoints and credentials in private files outside the checkout.

## Browser profile shape

The [Web settings reference](https://github.com/HJK6/pentacle-web/blob/main/docs/configuration.md)
covers host IDs, terminal transport and private paths. Use a separate
browser login secret and daemon credential. The host keeps both private.

## Fleet release targets

`fleet_release.example.json` is a separate JSON example for the CLI fleet
installer's explicit `--host-config` argument. It is not a web host config or
a daemon machines file. Replace its SSH targets and absolute release roots
with your own before running the installer; see
[CLI deployment](../services/agent-orch/deploy/README.md).

## Shared client settings

Browser profiles use the shared client config fields documented in the
[shared configuration reference](../docs/desktop_config.md), including host identity,
terminal transport and optional features. Setup and deployment use the web host
described above.
