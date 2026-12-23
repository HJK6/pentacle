# Pentacle setup

Follow [Quick start in README](README.md#quick-start) to clone and select the
latest stable release, install dependencies,
start the daemon, build the web client with `npm run build:web` and serve it with `node server`. See
[the web host reference](server/README.md).

Copy `pentacle.config.example.js` to a private file and select it with
`PENTACLE_CONFIG`. Use the [web configuration reference](docs/desktop_config.md)
for host names, colours, local identity, terminal transports, microphone and
limits settings. It also explains config warnings and upgrading an existing install.

For setup performed by an agent, follow [the agent checklist](AGENT_SETUP.md).
For remote clients, read [network and authentication setup](docs/REMOTE_AUTH.md).

Use `bin/pentacle doctor` for read-only checks. Adding `--live` creates a short provider conversation and closes it. Use [UPGRADE.md](UPGRADE.md) to upgrade
an existing install and `bin/pentacle version` to check installed identities.
