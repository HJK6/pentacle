# One release path

Releases use the [plain daemon release](plain_daemon_release.md), or its helper
route when helper identity changes. The mandatory merge gate and the release's
own serving-identity check remain required. Selective qualification, its
registry and the `--release-inputs` activation option are retired.

The nightly job soaks the deployed commit in its existing window. It does
not deploy, restart, or create another admission path.

`deploy/release_selection.py` now retains only the exact digest/file/manifest
validation helpers consumed by satellite pinning. These helpers do not provide
selective admission or certify installed fleet behavior. Satellite pinning and
its independent tests are unchanged.

Local synthetic tests and repository CI are not production deployment proof.
Release authority, installed readbacks and operational windows remain with the
release owner. See [public release](public_release.md) and the
[daemon deployment guide](../services/chat-stream-v2/deploy/daemon/README.md).
