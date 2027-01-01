# Web host runtime marker directory

PENTACLE_RUNTIME_DIR selects only the directory containing desktop-runtime.json. Unset or empty preserves exactly path.join(os.homedir(), '.pentacle'); a relative override remains relative to the process working directory. Other state, token and cache paths are unchanged.

[The Web runtime resolver](https://github.com/HJK6/pentacle-web/blob/main/main/runtime_paths.js) resolves at use time so an in-process host can set isolation after importing the client. The handshake writer preserves recursive mkdir and the exact JSON.stringify({ sha, pid, connected_at }) + newline bytes. Override write failures identify PENTACLE_RUNTIME_DIR, the target, and the original OS code/cause. There is no fallback to the real home. Default-path errors retain their original behavior.

The marker writer and its isolation tests live in Pentacle Web. The daemon
repository checks the assigned directory directly in
`test/fixtures/runner_home_probe.js`. Its parent test also checks the historic
marker path to detect writes outside the temporary home.

## Test isolation

The root runner pins PENTACLE_RUNTIME_DIR to its owned temporary home's .pentacle directory, so an inherited operator override cannot escape HOME isolation. The existing home-isolation assertions remain, with additional inherited-override sentinel assertions.

The web gate owns a separate temporary runtime directory across its initial in-process host and every replacement host. Replacement processes receive the same explicit env value. It restores the exact prior env state after cleanup and removes the runtime directory even with --keep; other debug evidence keeps its existing retention behavior. Setup/scenario errors also clean up. A removal error marks the gate verdict FAIL and yields nonzero. Host teardown uses the existing bounded owned-process TERM/KILL verifier.

A surviving host remains a failed-cleanup condition. Removing the runtime directory cannot prevent such a survivor from recreating it later; do not interpret a failed cleanup as proof that all files/processes are gone.

## Real hosts

Leave PENTACLE_RUNTIME_DIR unset on real web and fleet hosts. Deploy and update tooling outside this repository reads the marker at the default path; with the variable set those readbacks would not see it and would time out. The override exists for gates, tests and sandboxes. The web gate gives both its main run and its chained history-retention stage their own owned temporary runtime directory.
