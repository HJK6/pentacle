"""Public test bootstrap for the pure chat-stream examples."""

from __future__ import annotations

import os
import json
import sys
from pathlib import Path

import pytest


SERVICE_DIR = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
SERVICES_ROOT = SERVICE_DIR.parent
AGENT_ORCH_DIR = SERVICES_ROOT / "agent-orch"
TOOLS_DIR = SERVICE_DIR / "tools"
# The tmux socket belt: TMUX_TMPDIR is session-private and TMUX is dropped before anything runs.
pytest_plugins = ["capabilities", "_shared.tmux_belt"]

PUBLIC_SHARED_DIR = Path(__file__).resolve().parents[2] / "_shared"

for _path in reversed((SERVICE_DIR, TESTS_DIR, SERVICES_ROOT, AGENT_ORCH_DIR, TOOLS_DIR, PUBLIC_SHARED_DIR)):
    _text = str(_path)
    if _text not in sys.path:
        sys.path.insert(0, _text)

from module_paths import install as install_module_paths
install_module_paths()

# Some tools resolve host identity at import. Pin an invented identity before
# collection so results never depend on the operator's machine config.
os.environ["PENTACLE_HOST_ID"] = "test-host"

# The admission/auth tests construct Server() and assert its DEFAULT behavior
# (opt-ins OFF). Server() falls back to these env vars whenever the matching
# constructor arg is None, so an operator shell that exports any of them would
# silently flip a default and make the suite non-hermetic. PR #53 QA finding 1:
# the strict-default seat-token test depended on PENTACLE_SEAT_OPERATOR_AUTHORITY
# being unset, which conftest did not guarantee. Scrub every Server-constructor
# opt-in/identity env default before collection; a test that wants a flag on
# passes it explicitly to Server(), which overrides the (now-absent) env.
for _server_opt_in_env in (
    "PENTACLE_SEAT_OPERATOR_AUTHORITY",
    "PENTACLE_DOT_PRINCIPAL_STREAM_IDS",
    "PENTACLE_DOT_READ_ENABLED",
    "PENTACLE_DOT_TLS_PORT",
    "PENTACLE_DOT_TLS_CERT",
    "PENTACLE_DOT_TLS_KEY",
    "PENTACLE_DOT_TLS_BINDS",
    "PENTACLE_SYSTEM_PRODUCER_STREAM_ID",
    "PENTACLE_SYSTEM_PRODUCER_STREAM_TOKEN",
    "PENTACLE_SYSTEM_PRODUCER_STREAM_TOKEN_FILE",
    "PENTACLE_WORK_REPORT_READER_TOKEN_FILE",
    "PENTACLE_WORK_REPORT_READER_TOKEN",
):
    os.environ.pop(_server_opt_in_env, None)


@pytest.fixture(scope="session", autouse=True)
def _public_test_environment():
    """Keep the fixture namespace explicit without installing runtime hooks."""
    yield


@pytest.fixture(autouse=True)
def _legacy_full_replay_contract(request, monkeypatch):
    """Existing replay contracts select the documented rollback mode explicitly.

    Persisted-position behavior has its own real-process restart tests. Keep the
    older per-event replay, repair and accounting assertions unchanged.
    """
    if request.module.__name__.rsplit(".", 1)[-1] in {
        "test_ingest", "test_restart_replay", "test_tell_ingest_proof",
        "test_usage_accounting", "test_usage_provenance",
    }:
        monkeypatch.setenv("PENTACLE_INGEST_FORCE_FULL_REPLAY", "1")


@pytest.fixture
def ruling_spec_root(tmp_path, monkeypatch):
    """Ruling tests commission readable canonical work, without host memory."""
    root = tmp_path / "ruling-memory"
    for stem in ("demo__linked", "demo__other"):
        folder = root / "work/in_progress" / stem
        folder.mkdir(parents=True)
        (folder / "spec.md").write_text(
            f"---\nid: spec_{stem}\ntitle: Fixture work\nstatus: in_progress\n---\n## Goal\nImplement fixture work.\n")
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(root))
    return root


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items) -> None:
    """Apply the shared candidate list for direct pytest invocations."""
    if config.pluginmanager.hasplugin('quarantine_plugin'):
        return
    try:
        scripts = str(SERVICE_DIR.parents[1] / 'scripts')
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        from quarantine_list import load_quarantine, mark_quarantined
        selected = {row['id'] for row in load_quarantine(SERVICE_DIR.parents[1])['nonblocking_tests']}
        mark_quarantined(items, 'daemon', selected)
    except (OSError, ValueError, KeyError, TypeError, ImportError) as exc:
        config._quarantine_inventory_error = str(exc)
        print(f'quarantine inventory unavailable: {exc}', file=sys.stderr)


def pytest_sessionfinish(session, exitstatus) -> None:
    if getattr(session.config, '_quarantine_inventory_error', None) and exitstatus in (0, 5):
        session.exitstatus = 1


@pytest.fixture(autouse=True)
def _isolated_satellite_held_spans(tmp_path_factory, monkeypatch):
    """Keep satellite held-span state off the real ~/.local/state path.

    A `Satellite` built without `held_span_path` uses the production default;
    on a satellite host that file is live state a v2 satellite would deliver.
    """
    try:
        import usage_hold
    except ImportError:  # pragma: no cover - module absent on older trees
        yield
        return
    real_init = usage_hold.HeldSpans.__init__
    default = Path(os.path.expanduser(usage_hold.DEFAULT_PATH))
    base = tmp_path_factory.mktemp("held-spans")

    def init(self, path=usage_hold.DEFAULT_PATH, **kwargs):
        if Path(os.path.expanduser(str(path))) == default:
            path = base / "unfenced_usage.json"
        real_init(self, path, **kwargs)

    monkeypatch.setattr(usage_hold.HeldSpans, "__init__", init)
    yield


@pytest.fixture()
def isolated_tmux_env(tmp_path):
    """Keep bare tmux calls and child daemons on one owned test socket."""
    import subprocess
    from tmux_isolation import isolate_tmux
    # An independent context tears down after test-owned monkeypatch fixtures,
    # so injected subprocess failures cannot replace the cleanup transport.
    with pytest.MonkeyPatch.context() as isolation:
        wrapper, socket = isolate_tmux(tmp_path, isolation)
        try:
            yield wrapper
        finally:
            subprocess.run([wrapper, "kill-server"], check=False, capture_output=True, timeout=5)
            socket.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _no_live_smoke_notify(tmp_path, monkeypatch):
    """A real smoke failure raises a live notification; tests never reach the live CLI."""
    monkeypatch.setenv("PENTACLE_SMOKE_AGENT_ORCH", str(tmp_path / "no-live-agent-orch"))


@pytest.fixture(autouse=True)
def _isolated_chat_checkpoint(tmp_path, monkeypatch):
    import satellite
    monkeypatch.setattr(satellite, "DEFAULT_CHAT_CHECKPOINT_PATH", str(tmp_path / "satellite-chat.json"))


@pytest.fixture
def virtual_submission_clock(monkeypatch):
    """Advance proof polling with the existing clock; Store reads and loop timers stay real."""
    import asyncio
    from types import SimpleNamespace

    import submission_events
    from test_submission_events import _Clock

    clock = _Clock()
    monkeypatch.setattr(submission_events, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(submission_events, "asyncio", SimpleNamespace(
        sleep=clock.sleep, wait_for=asyncio.wait_for, TimeoutError=asyncio.TimeoutError,
    ))
    return clock


@pytest.fixture
def fixed_satellite_stats(monkeypatch):
    """Valid stats for usage journeys; machine sampling has dedicated coverage."""
    import satellite

    monkeypatch.setattr(satellite, "sample_machine_stats", lambda host: {
        "host": host, "cpu_load_1m": 0, "memory_used_bytes": 1,
        "memory_total_bytes": 2, "disk_used_bytes": 1,
        "disk_total_bytes": 2, "uptime_seconds": 10,
    })


@pytest.fixture
def short_pane_evidence_wait(monkeypatch):
    """Bound absent input proof for static synthetic panes through the existing knobs."""
    import comms

    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(comms, "SUBMISSION_EVIDENCE_POLL_S", 0.001)


@pytest.fixture(autouse=True)
def _fixture_transcript_echo(request, monkeypatch):
    """Stand in for the provider's transcript record in fixtures with no ingest (S2 PR 2).

    Claude and Codex sends and tells no longer read the pane; their proof is
    the transcript. Fixtures that model "submitted" as a fake pane screen and
    run no ingest get one USER record added to the event tail that the proof
    reads, after its watermark, while a waiter for that wire runs and the
    screen shows the paste submitted. It supplies the record only: nothing is
    stored, and the real reader still matches and decides. Tests of the real
    transcript path opt out with `@pytest.mark.real_transcript_proof`.
    """
    if request.node.get_closest_marker("real_transcript_proof") is not None:
        return
    import comms
    import store
    from boot_ready import SUBMIT_PREDICATES
    from claude_jsonl_norm import strip_peer_delivery_envelope

    waiting: dict[str, list[tuple[object, str]]] = {}
    evidence = comms.Comms._transcript_evidence
    tail = store.Store.fetch_session_event_tail_for_proof

    async def waiter(self, stream_id, body, watermark, proof):
        entry = (self, body)
        waiting.setdefault(stream_id, []).append(entry)
        try:
            return await evidence(self, stream_id, body, watermark, proof)
        finally:
            waiting[stream_id].remove(entry)

    async def submitted(sender, stream_id, body):
        host, name = sender.sessions.split(stream_id)
        row = sender.sessions.get(stream_id) or await sender.store.fetch_session(host, name) or {}
        provider = str(row.get("provider") or "")
        tmux = sender.hosts.tmux_for(host) if sender.hosts is not None else sender.spawnctl.tmux
        # A fixture may patch a transport's capture with another fake's method.
        pane = getattr(getattr(tmux, "capture", None), "__self__", tmux)
        screen = next((value for attr in ("screen", "_panes", "panes", "screens")
                       if (value := getattr(pane, attr, None)) is not None), None)
        if isinstance(screen, dict):
            screen = screen.get(name)
        return isinstance(screen, str) and provider in SUBMIT_PREDICATES and SUBMIT_PREDICATES[provider](screen, body)

    async def echoed_tail(self, stream_id, *, after_daemon_seq, limit, **kwargs):
        events = await tail(self, stream_id, after_daemon_seq=after_daemon_seq, limit=limit, **kwargs)
        for sender, body in list(waiting.get(stream_id, ())):
            if await submitted(sender, stream_id, body):
                events = [*events, {"kind": "USER", "stream_id": stream_id, "daemon_seq": after_daemon_seq + 1,
                                    "text": strip_peer_delivery_envelope(body)}]
        return events

    monkeypatch.setattr(comms.Comms, "_transcript_evidence", waiter)
    monkeypatch.setattr(store.Store, "fetch_session_event_tail_for_proof", echoed_tail)
