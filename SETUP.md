# Pentacle setup

Follow [Quick start](README.md#quick-start) to install the daemon and its
tested Web revision. See [Web host settings](https://github.com/HJK6/pentacle-web/blob/main/docs/configuration.md)
for host names, terminal transports and microphone settings. The
[daemon limits reference](docs/desktop_config.md#limits-health-contract)
explains how the daemon reports usage.

For setup performed by an agent, follow [the agent checklist](AGENT_SETUP.md).
You can [choose a planner for automatic threads](docs/assistant.md#3-check-automatic-threads)
separately from your assistant’s model.
For remote clients, read [network and authentication setup](docs/REMOTE_AUTH.md).

Use `bin/pentacle doctor` for read-only checks. Adding `--live` creates a short provider conversation and closes it. Use [UPGRADE.md](UPGRADE.md) to upgrade
an existing install and `bin/pentacle version` to check installed identities.
