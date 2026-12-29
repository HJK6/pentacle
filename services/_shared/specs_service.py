from __future__ import annotations

import asyncio
import copy
import logging
import os
import re
import json
import threading
import time
import stat
import hashlib
import io
from contextlib import contextmanager
import yaml
from collections import defaultdict
from collections.abc import Mapping
from concurrent.futures import Future
from types import MappingProxyType
from . import specs_parser
from pathlib import Path
from typing import Any, Callable, NamedTuple, Protocol

# The parser ships with the application; no host-local checkout is required.
from .specs_parser import (
    DEFAULT_STATUSES,
    SYNTHETIC_SPEC_PROGRESS,
    is_sync_conflict as _is_spec_sync_conflict,
    parse_work_folder,
    declared_spec_id,
    has_declared_spec_id,
)
from .work_observations import WorkFilesUnsettled, read_work_candidate



log = logging.getLogger(__name__)

# A warm admission can miss changed bytes in an unbound spec if its path,
# device, inode, size, mtime and ctime stay equal. It can also miss a persistent
# data read error in an unbound spec whose open and stat succeed. Strict would
# refuse on that error. Reuse expires 600 seconds after the strict capture.

SPEC_ID_RE = re.compile(r"^[A-Za-z0-9_-]+__[A-Za-z0-9_-]+$")
SPEC_DOCUMENT_PREFIXES = ("spec_", "work_")
SOURCE_READ_ERRORS = (OSError, ValueError, UnicodeError, yaml.YAMLError)
# Standalone SpecReaders use the same identity walker with their own roots and policies.
_IDENTITY_WALK_LOCK = threading.RLock()
# Parsed identity per spec path, shared by every walker and guarded by the walk
# lock. A standalone SpecReader starts with an empty cache, so without this each
# admission or report check parses the whole board again. The walk still reads
# and digests every file; an entry only replaces parsing the same bytes.
_PARSED_IDENTITIES: dict[Path, tuple[bytes, str, bool]] = {}


def _content_digest(content):
    return hashlib.sha256(content).digest() if content is not None else None


def _decode_identity_bytes(content):
    # Match Path.read_text's universal-newline behavior, including lone CR.
    with io.TextIOWrapper(io.BytesIO(content), encoding="utf-8", newline=None) as source:
        return source.read()


def _parse_identity_bytes(path, content):
    """Path-labelled parse boundary; content was captured without reopening."""
    return specs_parser.load_frontmatter(_decode_identity_bytes(content)) if content is not None else {}


def _input_token(captured):
    fingerprint, content, read_error = captured
    return fingerprint, _content_digest(content), read_error


def _spec_entry_names(directory):
    return frozenset(name for name in os.listdir(directory) if name.lower() == "spec.md")


def _folder_stamp(value):
    return value.st_dev, value.st_ino, value.st_mtime_ns, value.st_ctime_ns


# A folder changed this shortly before its capture may change again under the same timestamp.
FRESH_FOLDER_NS = 2_000_000_000


@contextmanager
def _bounded_directory(path: Path, *, parent_fd: int | None = None):
    """Open and recheck a directory chain without following ancestor symlinks."""
    if ".." in path.parts:
        raise ValueError("work_path_invalid")
    absolute = path.absolute()

    def open_chain():
        if parent_fd is not None:
            return os.open(absolute.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                           dir_fd=parent_fd)
        fd = os.open(absolute.anchor, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in absolute.parts[1:]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    fd = open_chain()
    before = os.fstat(fd)
    try:
        yield fd
        try:
            current = open_chain()
        except OSError as exc:
            raise WorkFilesUnsettled("work_files_unsettled") from exc
        try:
            after = os.fstat(current)
            if (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns):
                raise WorkFilesUnsettled("work_files_unsettled")
        finally:
            os.close(current)
    finally:
        os.close(fd)


class _BoundedSource:
    """Path-shaped source reader for the existing coherent two-file reader."""
    def __init__(self, fd: int, name: str):
        self.fd, self.name = fd, name

    def stat(self):
        return os.stat(self.name, dir_fd=self.fd, follow_symlinks=False)

    def is_symlink(self):
        return stat.S_ISLNK(self.stat().st_mode)

    def read_bytes(self, *, limit=None):
        fd = os.open(self.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("work_source_not_regular")
            with os.fdopen(fd, "rb", closefd=False) as source:
                return source.read() if limit is None else source.read(limit + 1)
        finally:
            os.close(fd)

    def read_text(self, *, encoding="utf-8"):
        return self.read_bytes().decode(encoding)


class _BoundedFolder:
    def __init__(self, path: Path, fd: int):
        self.path, self.fd = path, fd

    def __str__(self):
        return str(self.path)

    def __truediv__(self, name: str):
        if name not in ("spec.md", "summary.md"):
            raise ValueError("work_source_invalid")
        return _BoundedSource(self.fd, name)


class _TimerLike(Protocol):
    daemon: bool

    def start(self) -> None: ...

    def cancel(self) -> None: ...


def _resolve_specs_memory_root() -> tuple[Path | None, str]:
    configured = os.environ.get("PENTACLE_MEMORY_ROOT", "").strip()
    if not configured:
        return None, "not_configured"
    return Path(configured).expanduser(), "PENTACLE_MEMORY_ROOT"



class SpecResolutionUnavailable(ValueError):
    """Fresh identity inputs could not be captured within the local bound."""


class _IdentityIndex(Mapping):
    """Published together: aliases, declared owners and immutable file inputs."""
    def __init__(self, folders, identities):
        self._folders = MappingProxyType({key: tuple(value) for key, value in folders.items()})
        self.identities = MappingProxyType(dict(identities))
        owners = defaultdict(list)
        for path, (identity, declared) in identities.items():
            if declared:
                owners[identity].append((path.parent.name, path))
        self.owners = MappingProxyType({key: tuple(value) for key, value in owners.items()})
        self.collisions = frozenset(key for key, value in owners.items() if len(value) > 1)

    def __getitem__(self, key):
        return self._folders[key]

    def __iter__(self):
        return iter(self._folders)

    def __len__(self):
        return len(self._folders)


class _AdmissionSeal(NamedTuple):
    captured_at: float
    status_token: tuple | None
    folders: Mapping  # status folder -> item name -> (spec entry names, spec fingerprint, folder stamp)
    current: _IdentityIndex
    tree: _IdentityIndex
    precise: bool


class _CaptureBatch:
    def __init__(self):
        self.ready = Future()
        self.result = Future()
        self.started = False
        self.probing = False
        self.strict = False
        self.admission = False
        self.assignment_id = None


class SpecResolutionSnapshot:
    """Answers from one captured identity view, with tokens for later reads."""
    def __init__(self, service: "SpecsSubsystem", catalog, tree, inputs, seal=None) -> None:
        self._service, self._catalog, self._tree = service, catalog, tree
        self._inputs, self.admission_seal = inputs, seal
        self._base_seal = seal
        self._resolved: dict[str | None, dict[str, Any]] = {}

    def resolve_for_spawn(self, spec_id: str | None) -> dict[str, Any]:
        if spec_id not in self._resolved:
            self._resolved[spec_id] = self._service._resolve_from_indexes(
                self._catalog, self._tree, spec_id)
        # Candidate lists must not let a consumer mutate later answers.
        return {key: list(value) if isinstance(value, list) else value
                for key, value in self._resolved[spec_id].items()}

    def canonical_spec_identity(self, spec_id: str | None) -> str | None:
        return self._service._canonical_from_resolution(self.resolve_for_spawn(spec_id))

    def read_spec_text(self, spec_id: str) -> str:
        """One resolved spec's text, bound to the scan that captured this view.

        Reads only the target file; a byte that changed since the scan sealed
        it raises ``spec_changed`` rather than answering from newer content.
        """
        matches = self._service._matches_from_index(self._tree, spec_id)
        if len(matches) != 1:
            raise ValueError("spec_unresolved")
        content = self._verified_input(matches[0][1] / "spec.md")
        if content is None:
            raise ValueError("spec_changed")
        return content.decode("utf-8")

    def read_spec_status(self, spec_id: str) -> str:
        """The resolved work status from this same captured tree, without a second scan."""
        matches = self._service._declared_matches_from_index(self._tree, spec_id)
        if self._service._resolution_for_matches(matches) != "resolved":
            raise SpecResolutionUnavailable("spec_unresolved")
        return matches[0][0]

    def _verified_input(self, path):
        try:
            captured = self._service._read_identity_input(path)
        except (OSError, ValueError):
            raise SpecResolutionUnavailable("spec_changed") from None
        if _input_token(captured) != self._inputs[path]:
            raise SpecResolutionUnavailable("spec_changed")
        return captured[1]

    def observation_paths(self, ids):
        """An admission capture also covers attendance for exact declared IDs."""
        stamps, matches = {}, {}
        for spec in ids:
            owners = self._tree.owners.get(spec, ())
            if len(owners) != 1:
                return None
            _, folder = owners[0]
            if folder.name.startswith(("_", ".")) or len(self._service._matches_from_index(self._tree, spec)) != 1:
                return None
            matches[spec] = folder
            stamps[folder] = self._inputs[folder / "spec.md"][0]
        return stamps, matches

    def recheck_assignment(self, ids):
        """Catch newly duplicated or moved documents, including across a slow fallback."""
        seal = self.admission_seal
        if seal is not None and seal.precise:
            if self.checkpoint_index(self._service.memory_root) is None:
                raise SpecResolutionUnavailable("spec_identity_changed")
        self.verify(ids)

    def checkpoint_index(self, root):
        """Post-write metadata probe. Never use the earlier view alone as evidence."""
        seal = self.admission_seal
        if (self._service.memory_root == root and seal is not None and seal.precise
                and self._service._monotonic() - seal.captured_at < 600
                and self._service._probe_admission_seal(seal, base=self._base_seal) is not None):
            return seal.current
        return None

    def verify(self, ids):
        paths = {folder / "spec.md" for spec_id in ids
                 for match in (self._service._matches_from_index, self._service._declared_matches_from_index)
                 for _, folder in match(self._tree, spec_id)}
        for path in paths:
            self._verified_input(path)

    def resolution_for(self, spec_id: str | None) -> str | None:
        if not spec_id:
            return None
        return self._service._resolution_for_matches(
            self._service._matches_from_index(self._catalog, spec_id))


async def spec_resolution_view(specs: Any, *, ids=(), admission=False, join=True, tag_view=None, read_tags=None,
                               assignment_id=None) -> Any:
    """Coalesce tree captures with at most 16 callers and bounded assignment probes.

    A caller that grants something durable passes join=False: its view then never comes
    from a check that began before the request."""
    factory = getattr(specs, "spec_resolution_snapshot", None)
    if not callable(factory):
        return specs
    # Tests can reuse a subsystem across separate event loops.
    loop = asyncio.get_running_loop()
    state = getattr(specs, "_resolution_async", None)
    if state is None or state[0] is not loop:
        state = [loop, set(), 0, asyncio.Semaphore(12), 0]
        specs._resolution_async = state
    timing = [0., 0., 0.]

    async def run(call):
        submitted = time.monotonic()

        def measured():
            started = time.monotonic()
            timing[0] += started - submitted
            try:
                return call()
            finally:
                timing[1] += time.monotonic() - started

        return await asyncio.to_thread(measured if admission else call)

    async def capture(*, strict):
        joined = time.monotonic()
        batch, owner = specs._request_capture(strict=strict, admission=admission, join=join)
        if owner:
            batch.assignment_id = assignment_id
            async def drive():
                if not batch.ready.done():
                    await asyncio.shield(asyncio.wrap_future(batch.ready))
                    timing[2] += time.monotonic() - joined
                await run(lambda: specs._run_capture(batch))

            def drive_finished(task):
                state[1].discard(task)
                if task.cancelled() or task.exception() is not None:
                    specs._cancel_unstarted_capture(batch)

            task = asyncio.create_task(drive())
            state[1].add(task)
            task.add_done_callback(drive_finished)
        result = asyncio.wrap_future(batch.result)
        result.add_done_callback(lambda future: future.exception() if not future.cancelled() else None)
        try:
            return await asyncio.shield(result)
        finally:
            if not owner:
                timing[2] += time.monotonic() - joined

    def log_capture(outcome):
        log.info("qa_spec_capture outcome=%s executor_queue_ms=%.3f capture_work_ms=%.3f shared_wait_ms=%.3f",
                 outcome, *(seconds * 1000 for seconds in timing))

    # A strict reader holds the parser lock across both full reads. A warm
    # assignment can prove the same map afresh without touching that cache.
    # Run these probes off the event loop and bound the waiting burst.
    if admission and assignment_id and tag_view is None and hasattr(specs, "_busy_assignment_seal"):
        seal = specs._busy_assignment_seal()
        if seal is not None and state[4] < 32:
            state[4] += 1
            try:
                async with state[3]:
                    view = await run(lambda: specs._probe_assignment(seal, assignment_id, ids))
                if view is not None:
                    log_capture("reuse")
                    return view
            except asyncio.CancelledError:
                log_capture("cancelled")
                raise
            finally:
                state[4] -= 1

    if state[2] >= 16:
        if admission:
            log_capture("unavailable")
        raise SpecResolutionUnavailable("spec_resolution_overloaded")
    state[2] += 1
    outcome = "unavailable"
    try:
        if not hasattr(specs, "_request_capture"):
            return await run(factory)
        if not admission:
            view, _ = await capture(strict=True)
            return view
        view, reused = (tag_view, True) if tag_view is not None else await capture(strict=False)
        try:
            value = await run(read_tags or (lambda: view.verify(ids)))
        except SpecResolutionUnavailable:
            specs._discard_admission_seal(view.admission_seal)
            if reused:
                view, _ = await capture(strict=True)
                if tag_view is None:
                    try:
                        await run(lambda: view.verify(ids))
                    except SpecResolutionUnavailable:
                        specs._discard_admission_seal(view.admission_seal)
                        raise
                    outcome = "strict"
                    return view
            raise
        outcome = "reuse" if reused else "strict"
        return value if tag_view is not None else view
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        state[2] -= 1
        if admission:
            log_capture(outcome)


class SpecsSubsystem:
    def __init__(
        self,
        *,
        session_summaries: Callable[[], list[dict[str, Any]]],
        changed_callback: Callable[[list[str]], None],
        memory_root: str | Path | None = None,
        retry_interval_s: float = 60.0,
        debounce_s: float = 0.5,
        monotonic: Callable[[], float] = time.monotonic,
        timer_factory: Callable[[float, Callable[..., None], tuple[Any, ...]], _TimerLike] = threading.Timer,
    ) -> None:
        self._explicit_root = memory_root is not None
        self.memory_root, self.memory_root_source = ((Path(memory_root), "explicit") if self._explicit_root
                                                      else _resolve_specs_memory_root())
        if self.memory_root is not None:
            # Strict explicit roots must still admit their final component
            # through the no-follow reader, even when ancestors are aliases.
            self.memory_root = (self.memory_root.parent.resolve() / self.memory_root.name
                                if self._explicit_root else self.memory_root.resolve())
        self.session_summaries = session_summaries
        self.changed_callback = changed_callback
        self.retry_interval_s = retry_interval_s
        self.debounce_s = debounce_s
        self._monotonic = monotonic
        self._timer_factory = timer_factory
        self.disabled = self.memory_root is None or (not self._explicit_root and not self.memory_root.is_dir())
        # Each reuse checks captured content as well as metadata/read outcome.
        self._statuses: list[dict[str, Any]] = list(DEFAULT_STATUSES)
        self._status_order: dict[str, int] = {s["name"]: s["order"] for s in DEFAULT_STATUSES}
        self._statuses_fingerprint = object()
        self._statuses_lock = threading.Lock()
        self.subsystem_state = "disabled" if self.disabled else "polling"
        self.push_enabled = False
        self._observer: Any = None
        self._watchdog_unavailable = False
        self._stop = threading.Event()
        self._debounce_timer: _TimerLike | None = None
        self._debounce_generation = 0
        self._last_event_at = 0.0
        self._pending_spec_ids: set[str] = set()
        self._pending_goal_change = False
        self._lock = threading.Lock()
        self._presentation_cache_lock = threading.Lock()
        self._folder_index_cache: dict[str, list[tuple[str, Path]]] | None = None
        self._status_card_metadata_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._identity_cache = {}
        self._work_observation_cache = {}
        self._observed_declarations = {}
        self._probe_lock = threading.Lock()
        self._last_match = None
        self._capture_lock = threading.Lock()
        self._active_capture = self._pending_capture = None
        self._capture_waiters = 0
        self._admission_seal = None
        if self.disabled:
            log.warning(
                "specs subsystem disabled: memory root is missing or invalid source=%s path=%s",
                self.memory_root_source,
                self.memory_root,
            )

    def state_payload(self) -> str:
        return "disabled" if self.disabled else self.subsystem_state

    def start(self) -> None:
        self._attach_or_degrade()
        threading.Thread(target=self._retry_loop, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            if self._debounce_timer:
                self._debounce_timer.cancel()
                self._debounce_timer = None
        self._stop_observer()

    def _capture_statuses_input(self):
        return self._read_identity_input(self.memory_root / "work" / "statuses.json",
                                         allow_read_fallback=not self._explicit_root)

    def _load_statuses(self, *, captured=None) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Reuse parsed statuses only after checking current captured content."""
        if self.memory_root is None:
            return self._statuses, self._status_order
        if captured is None:
            captured = self._capture_statuses_input()
        token = _input_token(captured)
        with self._statuses_lock:
            if token != self._statuses_fingerprint:
                fingerprint, content, _read_error = captured
                if self._explicit_root:
                    if fingerprint is None:
                        statuses = list(DEFAULT_STATUSES)
                    else:
                        payload = json.loads(_decode_identity_bytes(content))
                        if not isinstance(payload, dict) or not isinstance(payload.get("statuses"), list):
                            raise ValueError("work_statuses_invalid")
                        statuses = payload["statuses"]
                        if any(not isinstance(item, dict) or not isinstance(item.get("name"), str)
                               or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", item["name"])
                               or isinstance(item.get("order"), bool) or not isinstance(item.get("order"), int)
                               for item in statuses):
                            raise ValueError("work_statuses_invalid")
                        if len({s["name"] for s in statuses}) != len(statuses):
                            raise ValueError("work_statuses_invalid")
                    order = {s["name"]: s["order"] for s in statuses}
                else:
                    try:
                        text = _decode_identity_bytes(content) if content is not None else None
                    except UnicodeError:
                        text = None
                    statuses, order = specs_parser.parse_statuses_text(text)
                self._statuses = statuses
                self._status_order = order
                self._statuses_fingerprint = token
            return self._statuses, self._status_order


    def _work_dirs(self, *, statuses=None) -> list[Path]:
        """All folders under `work/` that look like status buckets.

        Includes every entry in `statuses.json` AND any additional directories
        physically present under `work/` (so unknown-named folders still surface
        with `status_unknown: true` for callers that want to report them).
        """
        if self.disabled:
            return []
        work_root = self.memory_root / "work"
        if statuses is None:
            statuses = self._load_statuses()[0]
        known = [work_root / s["name"] for s in statuses]
        seen = {p.name for p in known}
        on_disk = []
        if work_root.is_dir():
            for child in work_root.iterdir():
                if child.is_dir() and child.name not in seen and not child.name.startswith((".", "_")) and not child.is_symlink():
                    on_disk.append(child)
        return known + on_disk

    def _scan_goal_candidates(self, now: float) -> dict:
        from .work_goals import parse_goal_facts
        from .work_observations import _signature
        goals, errors = {}, {}
        root = self.memory_root / "epics"
        def read(fd, name, path):
            source = _BoundedSource(fd, name)
            try:
                before = _signature(source)
                data = source.read_bytes(limit=1024 * 1024)
                if len(data) > 1024 * 1024:
                    raise ValueError("work_goal_source_too_large")
                facts = parse_goal_facts(data.decode("utf-8"))
                quality = "fresh"
                if before != _signature(source) or now - source.stat().st_mtime < self.debounce_s:
                    quality = "stale"
                item = {"quality": quality, "error": None if quality == "fresh" else "work_goal_unsettled",
                        "facts": facts, "source_hash": hashlib.sha256(data).hexdigest(), "path": str(path)}
                goals.setdefault(facts["epic_id"], []).append(item)
            except SOURCE_READ_ERRORS + (TypeError,):
                errors[str(path)] = {"quality": "error", "error": "work_goal_source_invalid"}
        try:
            with _bounded_directory(root) as fd:
                for name in sorted(os.listdir(fd)):
                    if name.startswith((".", "_")) or _is_spec_sync_conflict(name) or name == "README.md":
                        continue
                    mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                    if name.endswith(".md"):
                        read(fd, name, root / name)
                    elif stat.S_ISDIR(mode):
                        try:
                            with _bounded_directory(root / name, parent_fd=fd) as nested:
                                if "epic.md" in os.listdir(nested):
                                    read(nested, "epic.md", root / name / "epic.md")
                        except SOURCE_READ_ERRORS:
                            errors[str(root / name / "epic.md")] = {"quality": "error", "error": "work_goal_source_invalid"}
                    elif stat.S_ISLNK(mode):
                        errors[str(root / name / "epic.md")] = {"quality": "error", "error": "work_goal_source_invalid"}
        except FileNotFoundError:
            return {"goal_candidates": {}, "goal_errors": {}, "goals_available": False,
                    "goal_error": "work_goal_root_unavailable"}
        except SOURCE_READ_ERRORS:
            return {"goal_candidates": {}, "goal_errors": errors, "goals_available": False,
                    "goal_error": "work_goal_root_unavailable"}
        return {"goal_candidates": goals, "goal_errors": errors, "goals_available": True, "goal_error": None}

    def _uncertain_work_goals(self, candidates: dict, errors: dict) -> list[str]:
        """Read declared scope from either side of an unsettled or partial pair."""
        from .work_goals import EPIC_ID

        folders = {Path(path) for path in errors}
        goals = set()
        for group in candidates.values():
            for item in group:
                if item["quality"] != "fresh" or item["facts"].get("_epic_error"):
                    folders.add(Path(item["path"]))
                elif len(group) > 1:
                    # Duplicate spec IDs can declare different goals. Each
                    # coherent pair already carries its own validated scope.
                    epic = item["facts"].get("_epic")
                    if epic is not None:
                        goals.add(epic)
        for folder in folders:
            try:
                with _bounded_directory(folder) as fd:
                    for name in ("spec.md", "summary.md"):
                        try:
                            source = _BoundedSource(fd, name)
                            if source.is_symlink():
                                continue
                            text = source.read_bytes(limit=1024 * 1024).decode("utf-8")
                            epic = specs_parser.load_frontmatter(text).get("epic")
                        except SOURCE_READ_ERRORS:
                            continue
                        if isinstance(epic, str) and EPIC_ID.fullmatch(epic):
                            goals.add(epic)
            except SOURCE_READ_ERRORS:
                # Retained observations already fence the last known goal of a lost pair.
                continue
        return sorted(goals)

    def scan_work_observations(self, *, now: float | None = None) -> dict:
        """One depth-capped scan; no catalog or artifact reads and no persistence."""
        # A sweep also covers events missed on new/moved folders. Keep the
        # existing specs/card readers current when that backstop fires.
        self._invalidate_presentation_cache()
        now = time.time() if now is None else now
        root = self.memory_root
        prior_cache, self._work_observation_cache = self._work_observation_cache, {}
        cache = self._work_observation_cache
        if self._explicit_root:
            try:
                with _bounded_directory(root / "work"):
                    pass
            except (OSError, ValueError):
                return {"available": False, "root_configured": True, "error": "work_root_unavailable",
                        "candidates": {}, "errors": {}, "scanned_at": now}
        if not self._explicit_root and (root is None or not root.is_dir() or not (root / "work").is_dir()):
            self.disabled = True
            return {"available": False, "root_configured": root is not None,
                    "error": "work_root_unavailable", "candidates": {}, "errors": {}, "scanned_at": now}
        self.disabled = False
        candidates, errors = {}, {}
        try:
            for directory in self._spawn_work_dirs():
                if self._explicit_root:
                    try:
                        with _bounded_directory(directory) as fd:
                            # Enumeration is a read too: never follow a swapped
                            # status path or a symlink while classifying entries.
                            folders = []
                            for name in os.listdir(fd):
                                if name.startswith(("_", ".")) or _is_spec_sync_conflict(name):
                                    continue
                                try:
                                    mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                                except FileNotFoundError as exc:
                                    raise WorkFilesUnsettled("work_files_unsettled") from exc
                                if stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
                                    folders.append(directory / name)
                    except FileNotFoundError:
                        continue  # An absent configured bucket is ordinary.
                else:
                    if (directory.parent != root / "work" or not directory.is_dir() or directory.is_symlink()
                            or directory.name.startswith(("_", "."))):
                        continue
                    folders = directory.iterdir()
                for folder in folders:
                    if not self._explicit_root and (not folder.is_dir() or folder.is_symlink()
                            or folder.name.startswith(("_", ".")) or _is_spec_sync_conflict(folder)):
                        continue
                    try:
                        if self._explicit_root:
                            with _bounded_directory(folder) as fd:
                                conflicts = any(_is_spec_sync_conflict(name) and name.startswith(("spec.", "summary."))
                                                for name in os.listdir(fd))
                                fingerprint, candidate = self._cached_work_candidate(
                                    folder, directory.name, now, prior_cache, directory_fd=fd)
                        else:
                            conflicts = any(_is_spec_sync_conflict(p.name) and p.name.startswith(("spec.", "summary."))
                                            for p in folder.iterdir())
                            fingerprint, candidate = self._cached_work_candidate(folder, directory.name, now, prior_cache)
                        # Only coherent, fresh facts are reusable. Conflict state is
                        # checked on every walk and never contaminates those facts.
                        if candidate["quality"] == "fresh":
                            cache[folder] = (fingerprint, copy.deepcopy(candidate))
                        if conflicts:
                            candidate.update(quality="stale", error="work_sync_conflict")
                        candidates.setdefault(candidate["spec_id"], []).append(candidate)
                    except FileNotFoundError:
                        errors[str(folder)] = {"quality": "missing", "error": "work_file_missing"}
                    except WorkFilesUnsettled:
                        errors[str(folder)] = {"quality": "stale", "error": "work_files_unsettled"}
                    except (OSError, ValueError, UnicodeError) as exc:
                        errors[str(folder)] = {"quality": "error", "error": "work_read_error:" + type(exc).__name__}
                    except Exception as exc:
                        # YAML errors carry source text; never expose it on the wire.
                        import yaml
                        if not isinstance(exc, yaml.YAMLError):
                            raise
                        errors[str(folder)] = {"quality": "error", "error": "work_yaml_invalid"}
        except (OSError, ValueError) as exc:
            if not self._explicit_root and not isinstance(exc, OSError):
                raise
            return {"available": False, "root_configured": True,
                    "error": "work_scan_error:" + type(exc).__name__, "candidates": {}, "errors": {}, "scanned_at": now}
        return {"available": True, "root_configured": True, "error": None,
                "candidates": candidates, "errors": errors, "scanned_at": now,
                "uncertain_work_goals": self._uncertain_work_goals(candidates, errors),
                **self._scan_goal_candidates(now)}

    def observation_guard(self):
        """Metadata only. Changed goal sources require the ordinary membership pass."""
        if self.memory_root is None:
            return None
        root = self.memory_root / "epics"
        goals = {}
        try:
            if root.exists():
                with _bounded_directory(root) as fd:
                    for name in os.listdir(fd):
                        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        goals[name] = _folder_stamp(st)
                        if stat.S_ISDIR(st.st_mode):
                            goals[name, "epic.md"] = self._identity_fingerprint(root / name / "epic.md")
            return _input_token(self._capture_statuses_input()), goals
        except SOURCE_READ_ERRORS:
            return None

    def observation_declarations(self):
        """Only fresh full-scan parses. Do not pin the previous cache of complete item facts."""
        return {folder: (stamp[0], candidate["spec_id"], candidate["document_revisions"]["spec.md"])
                for folder, (stamp, candidate) in self._work_observation_cache.items()}

    def _observation_paths(self, ids, cache):
        """Check actual membership twice. Only changed or unknown declarations need parsing."""
        matches = {}
        aliases = {alias for spec in ids for alias in self._spec_id_aliases(spec)}
        stamps = {}
        for bucket in self._spawn_work_dirs():
            if not bucket.exists():
                continue
            with _bounded_directory(bucket) as fd:
                with os.scandir(fd) as entries:
                    for entry in entries:
                        name = entry.name
                        if name.startswith(("_", ".")) or _is_spec_sync_conflict(name):
                            continue
                        if entry.is_symlink():
                            return None
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        folder = bucket / name
                        path = folder / "spec.md"
                        try:
                            st = os.stat(name + "/spec.md", dir_fd=fd, follow_symlinks=False)
                        except FileNotFoundError:
                            token = None
                        else:
                            token = self._opened_fingerprint(path, st)
                        stamps[folder] = token
                        prior = cache.get(folder)
                        if (prior and token and token == prior[0]
                                and token[-1] % 1_000_000_000):
                            identity = prior[1]
                        else:
                            with _bounded_directory(folder, parent_fd=fd) as directory:
                                captured = self._read_identity_input(path, directory_fd=directory)
                            if captured[0] != token:
                                return None
                            identity = _parse_identity_bytes(path, captured[1]).get("id")
                        if identity not in ids and isinstance(identity, str) and aliases.intersection(
                                self._spec_id_aliases(identity)):
                            return None
                        if identity in ids:
                            if identity in matches:
                                return None
                            matches[identity] = folder
        return stamps, matches

    def scan_work_items(self, ids, memo, view=None):
        """Read current pairs without publishing partial entries into the shared scan cache."""
        cache, guard = memo
        now = time.time()
        try:
            if guard is None or guard != self.observation_guard():
                return None
            reuse = (isinstance(view, SpecResolutionSnapshot) and view._service is self
                     and view.admission_seal is not None and view.admission_seal.precise)
            first = view.observation_paths(ids) if reuse else self._observation_paths(ids, cache)
            if not first or first[1].keys() != ids:
                return None
            candidates = {}
            for spec, folder in first[1].items():
                with _bounded_directory(folder) as fd:
                    if any(_is_spec_sync_conflict(n) and n.startswith(("spec.", "summary."))
                           for n in os.listdir(fd)):
                        return None
                    fingerprint, candidate = self._cached_work_candidate(
                        folder, folder.parent.name, now, {}, directory_fd=fd)
                if (fingerprint[0] != first[0][folder] or candidate["spec_id"] != spec
                        or candidate["quality"] != "fresh"):
                    return None
                candidates[spec] = [candidate]
            if reuse:
                view.recheck_assignment(ids)
            elif first != self._observation_paths(ids, cache):
                return None
            if guard != self.observation_guard():
                return None
            return {"available": True, "scanned_at": now, "candidates": candidates, "errors": {}}
        except SOURCE_READ_ERRORS + (TypeError, KeyError):
            return None

    def _cached_work_candidate(self, folder, status, now, prior_cache, *, directory_fd=None):
        paths = (folder / "spec.md", folder / "summary.md")
        fingerprint = tuple(self._identity_fingerprint(path, directory_fd=directory_fd) for path in paths)
        cached = prior_cache.get(folder)
        source = folder if directory_fd is None else _BoundedFolder(folder, directory_fd)
        # Timestamps can alias for completed same-size edits. Reuse parsing only
        # after the coherent reader has captured and qualified both current files.
        candidate = read_work_candidate(source, status, now=now, quiet_s=self.debounce_s,
                                        previous=cached[1] if cached is not None else None)
        if fingerprint != tuple(self._identity_fingerprint(path, directory_fd=directory_fd) for path in paths):
            candidate.update(quality="stale", error="work_files_unsettled")
        return fingerprint, candidate

    def _spawn_work_dirs(self) -> list[Path]:
        """Configured status buckets used by authoritative spawn resolution.

        Spawn resolution is a correctness boundary, so its search space comes
        directly from ``statuses.json`` (or the parser's documented fallback
        when that file is unavailable).  In particular, it must not inherit a
        caller/target host or a partial lifecycle list from another subsystem.
        Unknown on-disk buckets remain visible to the presentation scanner via
        ``_work_dirs`` but cannot silently become spawn-authoritative.
        """
        if self.disabled:
            return []
        work_root = self.memory_root / "work"
        return [work_root / status["name"] for status in self._load_statuses()[0]]

    def _attach_or_degrade(self) -> None:
        if self.disabled or self._observer is not None or self._watchdog_unavailable:
            return
        try:
            try:
                from watchdog.events import FileSystemEventHandler
                from watchdog.observers import Observer
            except ModuleNotFoundError as exc:
                if exc.name != "watchdog":
                    raise
                # Optional package absent on a standard install. Keep root
                # health checks and periodic scans; only attachment is latched.
                self._watchdog_unavailable = True
                self.push_enabled = False
                self.subsystem_state = "polling"
                log.info("specs watcher unavailable: watchdog not installed; using polling")
                return

            subsystem = self

            class Handler(FileSystemEventHandler):
                def on_any_event(self, event) -> None:
                    subsystem._on_fs_event(event)

            observer = Observer()
            handler = Handler()
            # Subscribe only to the same bounded depth as source discovery.
            # Recursive watches would descend into each item's artifact tree.
            work_root = self.memory_root / "work"
            if not work_root.is_dir():
                raise FileNotFoundError(str(work_root))
            observer.schedule(handler, str(work_root), recursive=False)
            for directory in self._work_dirs():
                if not directory.is_dir() or directory.is_symlink():
                    continue
                observer.schedule(handler, str(directory), recursive=False)
                for folder in directory.iterdir():
                    if (folder.is_dir() and not folder.is_symlink() and not folder.name.startswith(("_", "."))
                            and not _is_spec_sync_conflict(folder)):
                        observer.schedule(handler, str(folder), recursive=False)
            epic_root = self.memory_root / "epics"
            if epic_root.is_dir() and not epic_root.is_symlink():
                observer.schedule(handler, str(epic_root), recursive=False)
                for directory in epic_root.iterdir():
                    if directory.is_dir() and not directory.is_symlink() and not directory.name.startswith((".", "_")):
                        observer.schedule(handler, str(directory), recursive=False)
            observer.start()
            self._observer = observer
            self._invalidate_presentation_cache()
            self.push_enabled = True
            self.subsystem_state = "watching"
        except Exception as exc:
            self._stop_observer()
            self.push_enabled = False
            self.subsystem_state = "polling"
            log.warning("specs watcher attach failed; falling back to polling: %s", exc)

    def _stop_observer(self) -> None:
        observer = self._observer
        self._observer = None
        if observer is not None:
            observer.stop()
            observer.join(timeout=2)

    def _retry_loop(self) -> None:
        while not self._stop.wait(self.retry_interval_s):
            self.disabled = self.memory_root is None or not self.memory_root.is_dir()
            if not self.push_enabled:
                self._attach_or_degrade()

    def _on_fs_event(self, event) -> None:
        # Inotify also reports our own opens/reads; those must not trigger a
        # new scan, or observation reads create an unbounded feedback loop.
        event_type = getattr(event, "event_type", None)
        if event_type is not None and event_type not in {"created", "modified", "deleted", "moved", "closed"}:
            return
        if not self.push_enabled:
            return
        paths = [Path(str(getattr(event, "src_path", "") or ""))]
        if getattr(event, "dest_path", None):
            paths.append(Path(str(event.dest_path)))
        ids = {
            spec_id
            for path in paths
            if not _is_spec_sync_conflict(path)
            for spec_id in [self.spec_id_for_path(path)]
            if spec_id
        }
        goal_change = any(path == self.memory_root / "epics" or self.memory_root / "epics" in path.parents for path in paths)
        if not ids and not goal_change:
            return
        self._invalidate_presentation_cache()
        with self._lock:
            self._pending_goal_change |= goal_change
            self._pending_spec_ids.update(ids)
            self._debounce_generation += 1
            self._last_event_at = self._monotonic()
            generation = self._debounce_generation
            if self._debounce_timer:
                self._debounce_timer.cancel()
            self._debounce_timer = self._timer_factory(self.debounce_s, self._flush_debounce, (generation,))
            self._debounce_timer.daemon = True
            self._debounce_timer.start()

    def _flush_debounce(self, generation: int) -> None:
        with self._lock:
            if generation != self._debounce_generation:
                return
            quiet_for = self._monotonic() - self._last_event_at
            if quiet_for < self.debounce_s:
                delay = max(0.001, self.debounce_s - quiet_for)
                self._debounce_timer = self._timer_factory(delay, self._flush_debounce, (generation,))
                self._debounce_timer.daemon = True
                self._debounce_timer.start()
                return
            spec_ids = sorted(self._pending_spec_ids)
            goal_change = self._pending_goal_change
            self._pending_goal_change = False
            self._pending_spec_ids.clear()
            self._debounce_timer = None
        if not spec_ids and not goal_change:
            return
        self.changed_callback(spec_ids)

    def spec_id_for_path(self, path: Path) -> str | None:
        try:
            rel = path.resolve().relative_to((self.memory_root / "work").resolve())
        except Exception:
            return None
        # Accept any folder under work/ (including unknown ones) — the parser
        # surfaces unknowns with `status_unknown: true` rather than dropping
        # them silently.
        if any(part.startswith(("_", ".")) for part in rel.parts) or len(rel.parts) > 3:
            return None
        if len(rel.parts) == 3 and rel.parts[2] not in ("spec.md", "summary.md"):
            return None
        return rel.parts[1] if len(rel.parts) >= 2 else "*" if rel.parts else None

    def _sync_conflict_count(self) -> int:
        if self.disabled:
            return 0
        root = self.memory_root / "work"
        return sum(1 for path in root.rglob("*") if _is_spec_sync_conflict(path)) if root.exists() else 0

    @staticmethod
    def _identity_fingerprint(path, *, directory_fd=None):
        try:
            value = (path.lstat() if directory_fd is None else
                     os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False))
        except FileNotFoundError:
            return None
        return SpecsSubsystem._opened_fingerprint(path, value)

    @staticmethod
    def _opened_fingerprint(path, value):
        if not stat.S_ISREG(value.st_mode):
            raise SpecResolutionUnavailable("spec_identity_not_regular")
        return (str(path), value.st_dev, value.st_ino, value.st_size,
                value.st_mtime_ns, value.st_ctime_ns)

    def _read_identity_input(self, path, *, directory_fd=None, allow_read_fallback=False):
        """Capture one bounded regular file, retaining a permitted read failure."""
        if directory_fd is None:
            with _bounded_directory(path.parent) as directory:
                return self._read_identity_input(path, directory_fd=directory,
                                                 allow_read_fallback=allow_read_fallback)
        before = self._identity_fingerprint(path, directory_fd=directory_fd)
        if before is None:
            return None, None, None
        content, read_error, fd = None, None, None
        try:
            try:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=directory_fd)
            except OSError as exc:
                if not allow_read_fallback:
                    raise
                read_error = type(exc).__name__
            if fd is not None and self._opened_fingerprint(path, os.fstat(fd)) != before:
                raise SpecResolutionUnavailable("spec_identity_changed")
            if fd is not None:
                try:
                    with os.fdopen(fd, "rb", closefd=False) as source:
                        content = source.read()
                except OSError as exc:
                    if not allow_read_fallback:
                        raise
                    read_error = type(exc).__name__
                if self._opened_fingerprint(path, os.fstat(fd)) != before:
                    raise SpecResolutionUnavailable("spec_identity_changed")
            if self._identity_fingerprint(path, directory_fd=directory_fd) != before:
                raise SpecResolutionUnavailable("spec_identity_changed")
        finally:
            if fd is not None:
                os.close(fd)
        return before, content, read_error

    def _scan_folders_by_id(self, status_dirs=None, *, strict=False, identity_only=False,
                           manifest=None):
        """Capture and seal current bytes; parse only changed content.

        Keep only the current tree's inputs. A failed capture never publishes
        partial inputs or falls back to a last-success authorization snapshot.
        """
        with _IDENTITY_WALK_LOCK:
            folders, identities, cache, inputs, directories = defaultdict(list), {}, {}, {}, {}
            for status_dir in self._work_dirs() if status_dirs is None else status_dirs:
                try:
                    before = status_dir.lstat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(before.st_mode):
                    continue
                fingerprint = (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns)
                members = set()
                directories[status_dir] = (fingerprint, members)
                if manifest is not None:
                    manifest[status_dir] = ()
                with _bounded_directory(status_dir) as status_fd:
                    for child in status_dir.iterdir():
                        if _is_spec_sync_conflict(child):
                            continue
                        # Classify once on the open parent. Never follow a
                        # symlink, even when a directory is being replaced.
                        mode = os.stat(child.name, dir_fd=status_fd, follow_symlinks=False).st_mode
                        if not stat.S_ISDIR(mode):
                            continue
                        members.add(child.name)
                        path = child / "spec.md"
                        try:
                            with _bounded_directory(child, parent_fd=status_fd) as directory:
                                folder = os.fstat(directory)
                                captured = self._read_identity_input(path, directory_fd=directory)
                                if manifest is not None:
                                    fresh = time.time_ns() - folder.st_ctime_ns < FRESH_FOLDER_NS
                                    try:
                                        manifest[path] = (_spec_entry_names(directory), captured[0],
                                                          None if fresh else _folder_stamp(folder))
                                    except OSError:
                                        manifest[path] = None
                            fingerprint, content, _read_error = captured
                            token = _input_token(captured)
                            digest = token[1]
                            prior = self._identity_cache.get(path)
                            parsed = _PARSED_IDENTITIES.get(path)
                            observed = self._observed_declarations.get(child) if manifest is not None else None
                            if prior is not None and prior[3] == digest:
                                declared_id, has_id = prior[1:3]
                            elif parsed is not None and parsed[0] == digest:
                                declared_id, has_id = parsed[1:]
                            elif (observed and digest and observed[2] == digest.hex() and b"\r" not in content):
                                # Same YAML parser, byte for byte. Keep both strict reads
                                # and membership checks. CR handling differs between readers.
                                declared_id, has_id = observed[1], True
                            else:
                                front = _parse_identity_bytes(path, content)
                                has_id = bool(front.get("id"))
                                declared_id = str(front.get("id") or child.name)
                                if digest is not None:
                                    _PARSED_IDENTITIES[path] = (digest, declared_id, has_id)
                        except SOURCE_READ_ERRORS:
                            if strict:
                                raise SpecResolutionUnavailable("spec_identity_unavailable") from None
                            continue
                        inputs.setdefault(status_dir, {})[path] = token
                        if manifest is None:
                            cache[path] = (fingerprint, declared_id, has_id, digest)
                        identities[child] = (declared_id, has_id)
                        aliases = set(self._spec_id_aliases(declared_id))
                        if self._folder_name_is_declared_alias(child.name, declared_id):
                            aliases.add(child.name)
                        for alias in aliases:
                            folders[alias].append((status_dir.name, child))
            # Recheck the whole capture. Checkpoints may tolerate body-only
            # publication; their reader separately binds the consumed target
            # to the full captured token. Other consumers seal every byte.
            for status_dir, paths in inputs.items():
                with _bounded_directory(status_dir) as status_fd:
                    for path, captured in paths.items():
                        with _bounded_directory(path.parent, parent_fd=status_fd) as directory:
                            current = self._read_identity_input(path, directory_fd=directory)
                        if _input_token(current) != captured:
                            if not identity_only:
                                raise SpecResolutionUnavailable("spec_identity_changed")
                            front = _parse_identity_bytes(path, current[1])
                            identity = (str(front.get("id") or path.parent.name), bool(front.get("id")))
                            if identity != identities[path.parent]:
                                raise SpecResolutionUnavailable("spec_identity_changed")
            # Directory timestamps can repeat across a mkdir. Recheck actual
            # membership, including empty buckets and newly created statuses.
            if strict and set(self._work_dirs(statuses=[])).difference(directories):
                raise SpecResolutionUnavailable("spec_identity_changed")
            for path, (fingerprint, members) in directories.items():
                value = path.lstat()
                if (value.st_dev, value.st_ino, value.st_mtime_ns, value.st_ctime_ns) != fingerprint:
                    raise SpecResolutionUnavailable("spec_identity_changed")
                with _bounded_directory(path) as fd, os.scandir(fd) as entries:
                    current = {entry.name for entry in entries
                               if entry.is_dir(follow_symlinks=False) and not _is_spec_sync_conflict(path / entry.name)}
                    if current != members:
                        raise SpecResolutionUnavailable("spec_identity_changed")
            for path in [path for path in _PARSED_IDENTITIES if path.parent.parent in directories
                         and path not in inputs.get(path.parent.parent, ())]:
                del _PARSED_IDENTITIES[path]
            index = _IdentityIndex(folders, identities)
            if manifest is not None:
                index.inputs = MappingProxyType({path: token for paths in inputs.values() for path, token in paths.items()})
            else:
                self._identity_cache = cache
            return index

    def _probe_folders(self, status_dirs, sealed):
        """Raise unless every item folder still matches the sealed capture.

        An unmoved folder stamp proves its entry names, so only moved or fresh folders are
        opened. The second pass proves one instant at which the whole tree matched.
        """
        for _ in range(2):
            found = set()
            for status_dir in status_dirs:
                if status_dir.is_symlink() or not status_dir.is_dir():
                    continue
                found.add(status_dir)
                expected = sealed.get(status_dir)
                if expected is None:
                    raise SpecResolutionUnavailable("spec_identity_changed")
                with _bounded_directory(status_dir) as status_fd:
                    with os.scandir(status_fd) as entries:
                        members = {entry.name for entry in entries if entry.is_dir(follow_symlinks=False)
                                   and (entry.name in expected or not _is_spec_sync_conflict(status_dir / entry.name))}
                    if members != expected.keys():
                        raise SpecResolutionUnavailable("spec_identity_changed")
                    for name, (entry_names, fingerprint, stamp) in expected.items():
                        if stamp is None or _folder_stamp(
                                os.stat(name, dir_fd=status_fd, follow_symlinks=False)) != stamp:
                            with _bounded_directory(status_dir / name, parent_fd=status_fd) as directory:
                                if _spec_entry_names(directory) != entry_names:
                                    raise SpecResolutionUnavailable("spec_identity_changed")
                        try:
                            value = os.stat(f"{name}/spec.md", dir_fd=status_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            current = None
                        else:
                            current = self._opened_fingerprint(fingerprint and fingerprint[0], value)
                        if current != fingerprint:
                            raise SpecResolutionUnavailable("spec_identity_changed")
            if found != sealed.keys():
                raise SpecResolutionUnavailable("spec_identity_changed")

    def _folders_by_id(self) -> dict[str, list[tuple[str, Path]]]:
        if not self.push_enabled:
            return self._scan_folders_by_id()
        with self._presentation_cache_lock:
            if self._folder_index_cache is None:
                self._folder_index_cache = self._scan_folders_by_id()
            return self._folder_index_cache

    def _invalidate_presentation_cache(self) -> None:
        with self._presentation_cache_lock:
            self._folder_index_cache = None
            self._status_card_metadata_cache.clear()

    def _spec_id_aliases(self, spec_id: str | None) -> list[str]:
        if not spec_id:
            return []
        aliases = [spec_id]
        for prefix in SPEC_DOCUMENT_PREFIXES:
            if spec_id.startswith(prefix):
                folder_id = spec_id[len(prefix):]
                if folder_id and folder_id not in aliases:
                    aliases.append(folder_id)
        return aliases

    def _folder_name_is_declared_alias(self, folder_id: str, declared_id: str) -> bool:
        """Accept a folder spelling only when this document proves the alias.

        The folder and declared IDs must retain the exact topic, and their
        repository tokens may differ only by hyphen/underscore spelling. This
        establishes aliases inside one document; it never compares two
        independently declared documents through a folded key.
        """
        aliases = self._spec_id_aliases(declared_id)
        declared_bare = aliases[-1] if aliases else ""
        if folder_id == declared_bare:
            return True
        if "__" not in folder_id or "__" not in declared_bare:
            return False
        folder_repo, folder_topic = folder_id.split("__", 1)
        declared_repo, declared_topic = declared_bare.split("__", 1)
        return (
            folder_topic == declared_topic
            and folder_repo.replace("-", "_") == declared_repo.replace("-", "_")
        )

    def _normalized_spec_id(self, spec_id: str | None) -> str:
        """Normalize legacy presentation/coordination spellings by family.

        This compatibility key is deliberately not a proof of document
        identity.  Resolver-proven canonical identity is used only by
        provenance and attestation paths.
        """
        aliases = self._spec_id_aliases(spec_id)
        canonical = aliases[-1] if aliases else ""
        if "__" not in canonical:
            return canonical
        repo, topic = canonical.split("__", 1)
        return f"{repo.replace('-', '_')}__{topic}"

    def equivalent_spec_ids(self, left: str | None, right: str | None) -> bool:
        """Legacy family equivalence for presentation and coordination only."""
        if not left or not right:
            return False
        return (
            bool(set(self._spec_id_aliases(left)).intersection(self._spec_id_aliases(right)))
            or self._normalized_spec_id(left) == self._normalized_spec_id(right)
        )

    def canonical_spec_identity(self, spec_id: str | None) -> str | None:
        """Return one resolver-proven frontmatter identity, or fail closed.

        Folder spellings and declared ids are aliases only when the live work
        tree resolves both to exactly one document. No character folding may
        create an identity shared by independently declared documents.
        """
        return self._canonical_from_resolution(self.resolve_for_spawn(spec_id))

    @staticmethod
    def _canonical_from_resolution(resolution: dict[str, Any]) -> str | None:
        identity = resolution.get("canonical_spec_id")
        return str(identity) if resolution.get("resolution") == "resolved" and identity else None

    def canonical_spec_identities(self, spec_ids) -> dict:
        """``canonical_spec_identity`` for several ids from one shared snapshot.

        One catalog lookup and one fresh tree scan serve every id, instead of
        a full work-tree walk per id; each result is what a single call
        against the same tree returns.
        """
        ids = list(dict.fromkeys(spec_ids))
        if not any(ids):
            return {spec_id: None for spec_id in ids}
        snapshot = self.spec_resolution_snapshot()
        return {spec_id: snapshot.canonical_spec_identity(spec_id) for spec_id in ids}

    def _view_from_seal(self, seal):
        current = seal.current
        cached = self._folder_index_cache
        catalog = current
        if self.push_enabled and cached is not None:
            catalog = _IdentityIndex(
                {key: [entry for entry in entries if entry[1] in current.identities]
                 for key, entries in cached.items()}, current.identities)
        return SpecResolutionSnapshot(self, catalog, seal.tree, current.inputs, seal)

    def _discard_admission_seal(self, seal):
        with self._capture_lock:
            if self._admission_seal is seal:
                self._admission_seal = None

    def _request_capture(self, *, strict, admission=False, join=True):
        with self._capture_lock:
            active = self._active_capture
            owner = False
            if active is None:
                batch = self._active_capture = _CaptureBatch()
                batch.ready.set_result(None)
                owner = True
            elif not active.started or (join and not strict and active.probing):
                # Only warm admission callers can join a walk already underway.
                batch = active
            else:
                if self._pending_capture is None:
                    self._pending_capture = _CaptureBatch()
                    owner = True
                batch = self._pending_capture
            batch.strict |= strict
            batch.admission |= admission
            return batch, owner

    def _advance_capture(self):
        # Called with the queue lock held, after the old batch is finished.
        self._active_capture, self._pending_capture = self._pending_capture, None
        if self._active_capture is not None:
            self._active_capture.ready.set_result(None)

    def _cancel_unstarted_capture(self, batch):
        with self._capture_lock:
            if batch.started or batch.result.done():
                return
            batch.result.set_exception(SpecResolutionUnavailable("spec_identity_unavailable"))
            if self._active_capture is batch:
                self._advance_capture()
            elif self._pending_capture is batch:
                self._pending_capture = None

    def _run_capture(self, batch):
        with _IDENTITY_WALK_LOCK:
            failure = None
            try:
                with self._capture_lock:
                    if batch.result.done():
                        return
                    batch.started = True
                    seal = self._admission_seal
                    batch.probing = (not batch.strict and seal is not None and seal.precise
                                     and self._monotonic() - seal.captured_at < 600)
                view = self._probe_admission_seal(seal) if batch.probing else None
                if view is None and batch.probing and batch.assignment_id:
                    view = self._changed_assignment_view(seal, batch.assignment_id)
                if view is None:
                    with self._capture_lock:
                        batch.probing = False
                    if not batch.strict:
                        self._discard_admission_seal(seal)
                    view = self._strict_capture(admission=batch.admission)
            except BaseException as exc:
                failure = exc
            with self._capture_lock:
                if failure is None:
                    batch.result.set_result((view, batch.probing))
                else:
                    batch.result.set_exception(failure)
                self._advance_capture()

    def _busy_assignment_seal(self):
        with self._capture_lock:
            seal = self._admission_seal
            if seal is None or not seal.precise or self._monotonic() - seal.captured_at >= 600:
                return None
            if self._active_capture is not None and self._active_capture.strict:
                return seal
        # A standalone reader may own the global walk without a local batch.
        if _IDENTITY_WALK_LOCK.acquire(blocking=False):
            _IDENTITY_WALK_LOCK.release()
            return None
        return seal

    def _probe_assignment(self, seal, spec_id, ids):
        if self._admission_seal is not seal:
            return None
        view = self._probe_admission_seal(seal) or self._changed_assignment_view(seal, spec_id)
        if view is not None:
            try:
                view.verify(ids)
            except SpecResolutionUnavailable:
                self._discard_admission_seal(seal)
                return None
            if self._admission_seal is seal and self._monotonic() - seal.captured_at < 600:
                return view

    def _changed_assignment_view(self, seal, spec_id):
        """One changed body, identical declaration. Never extend or replace the shared seal."""
        owners = seal.tree.owners.get(spec_id, ())
        if len(owners) != 1:
            return None
        _, folder = owners[0]
        path = folder / "spec.md"
        try:
            first = self._read_identity_input(path)
            if (not first[0] or first[0] == seal.current.inputs[path][0]
                    or _parse_identity_bytes(path, first[1]).get("id") != spec_id):
                return None
            # Keep every alias, member and bucket fixed. Recheck the entry
            # names even when a directory timestamp repeats after replacement.
            folders = dict(seal.folders)
            bucket = folders[folder.parent] = dict(folders[folder.parent])
            bucket[folder.name] = (bucket[folder.name][0], first[0], None)
            current = copy.copy(seal.current)
            current.inputs = MappingProxyType({**current.inputs, path: _input_token(first)})
            updated = seal._replace(current=current, folders=MappingProxyType(folders))
            view = self._probe_admission_seal(updated, base=seal)
            if view is not None:
                view._verified_input(path)
            return view
        except SOURCE_READ_ERRORS:
            return None

    def _probe_admission_seal(self, seal, *, base=None):
        try:
            with _bounded_directory(self.memory_root / "work"):
                config = self._capture_statuses_input()
                if _input_token(config) != seal.status_token:
                    return None
                statuses, _ = self._load_statuses(captured=config)
                # A metadata-only probe needs no parser lock. Share its proof
                # only if both passes began after this caller read the config.
                requested = time.monotonic_ns()
                with self._probe_lock:
                    last = self._last_match
                    if last is None or last[0] is not seal or last[1] <= requested:
                        started = time.monotonic_ns()
                        self._probe_folders(self._work_dirs(statuses=statuses), seal.folders)
                        self._last_match = (seal, started)
                match = (_input_token(self._capture_statuses_input()) == seal.status_token
                         and not set(self._work_dirs(statuses=[])).difference(seal.folders))
            if (match and self._admission_seal is (base or seal)
                    and self._monotonic() - seal.captured_at < 600):
                view = self._view_from_seal(seal)
                view._base_seal = base or seal
                return view
        except SOURCE_READ_ERRORS:
            return None

    def spec_resolution_snapshot(self) -> "SpecResolutionSnapshot":
        """A synchronous caller joins the same freshness queue as async callers."""
        with self._capture_lock:
            if self._capture_waiters >= 16:
                raise SpecResolutionUnavailable("spec_resolution_overloaded")
            self._capture_waiters += 1
        try:
            batch, owner = self._request_capture(strict=True)
            if owner:
                batch.ready.result()
                self._run_capture(batch)
            view, _ = batch.result.result()
            return view
        finally:
            with self._capture_lock:
                self._capture_waiters -= 1

    def _strict_capture(self, *, admission):
        # One bounded retry for a concurrent filesystem mutation.
        for attempt in range(2):
            try:
                if self.memory_root is not None and not (self.memory_root / "work").is_dir():
                    raise SpecResolutionUnavailable("spec_root_unavailable")
                root = self.memory_root / "work" if self.memory_root else None
                root_before = root.stat() if root else None
                config_before = self._capture_statuses_input() if root else None
                statuses, _order = self._load_statuses(captured=config_before)
                allowed = {root / status["name"] for status in statuses} if root else set()
                manifest = {}
                current = self._scan_folders_by_id(status_dirs=self._work_dirs(statuses=statuses),
                                                   strict=True, manifest=manifest)
                tree = _IdentityIndex(
                    {key: [entry for entry in entries if entry[1].parent in allowed]
                     for key, entries in current.items()},
                    {path: identity for path, identity in current.identities.items() if path.parent in allowed})
                if root:
                    root_after = root.stat()
                    if ((root_before.st_dev, root_before.st_ino, root_before.st_mtime_ns, root_before.st_ctime_ns)
                            != (root_after.st_dev, root_after.st_ino, root_after.st_mtime_ns, root_after.st_ctime_ns)
                            or _input_token(config_before) != _input_token(self._capture_statuses_input())):
                        raise SpecResolutionUnavailable("spec_identity_changed")
                precise = any(token[0] and token[0][-1] % 1_000_000_000
                              for token in (config_before, *current.inputs.values()) if token)
                folders = {path: {} for path, entry in manifest.items() if entry == ()}
                for path, entry in manifest.items():
                    if entry:
                        folders[path.parent.parent][path.parent.name] = entry
                seal = _AdmissionSeal(self._monotonic(), _input_token(config_before) if root else None,
                                      MappingProxyType(folders), current, tree, precise)
                snapshot = self._view_from_seal(seal)
                self._identity_cache = {path: (token[0], *current.identities[path.parent], token[1])
                                        for path, token in current.inputs.items()}
                if admission and root and not config_before[2] and None not in manifest.values():
                    with self._capture_lock:
                        self._admission_seal = seal
                return snapshot
            except (OSError, ValueError):
                if attempt:
                    raise SpecResolutionUnavailable("spec_identity_unavailable") from None

    def _matches_for_spec_id(self, spec_id: str | None) -> list[tuple[str, Path]]:
        return self._matches_from_index(self._folders_by_id(), spec_id)

    def _matches_from_index(
        self,
        folders: dict[str, list[tuple[str, Path]]],
        spec_id: str | None,
    ) -> list[tuple[str, Path]]:
        matches: list[tuple[str, Path]] = []
        seen: set[Path] = set()
        for alias in self._spec_id_aliases(spec_id):
            for match in folders.get(alias, []):
                if match[1] in seen:
                    continue
                seen.add(match[1])
                matches.append(match)
        return matches

    def _declared_matches_from_index(
        self,
        folders: dict[str, list[tuple[str, Path]]],
        spec_id: str,
    ) -> list[tuple[str, Path]]:
        """Return folders explicitly indexed by a requested spelling.

        The index contains each folder name and each declared frontmatter id.
        Those are resolver-proven aliases for the same document; a distinct
        document with a merely fold-equivalent spelling cannot enter the set.
        """
        direct_matches = [
            match
            for match in self._matches_from_index(folders, spec_id)
            if folders.identities[match[1]][1]
        ]
        declared_ids = {folders.identities[folder][0] for _status, folder in direct_matches}
        matches = list(direct_matches)
        seen = {folder for _status, folder in matches}
        for declared_id in declared_ids:
            for match in self._matches_from_index(folders, declared_id):
                if match[1] in seen or folders.identities[match[1]][0] != declared_id:
                    continue
                seen.add(match[1])
                matches.append(match)
        return matches

    @staticmethod
    def _resolution_for_matches(matches: list[tuple[str, Path]]) -> str:
        return "zero_matches" if not matches else "multiple_matches" if len(matches) > 1 else "resolved"

    def _candidate_paths(self, matches: list[tuple[str, Path]]) -> list[str]:
        candidates: list[str] = []
        for _status, folder in matches:
            spec_path = folder / "spec.md"
            try:
                candidates.append(spec_path.relative_to(self.memory_root).as_posix())
            except ValueError:
                candidates.append(str(spec_path))
        return sorted(candidates)

    def resolve_for_spawn(self, spec_id: str | None) -> dict[str, Any]:
        """Resolve a spawn binding against the cache, then the live work tree.

        The presentation index may lag Syncthing or miss an invalidation event.
        It is useful as the cheap first lookup, but ``work/`` is the memory
        model's source of truth. Missing cached paths are discarded, and any
        cache/tree disagreement is settled by a fresh tree scan.
        """
        if not spec_id:
            return {
                "resolution": None,
                "source": "work_tree",
                "catalog_resolution": None,
                "tree_resolution": None,
                "catalog_candidates": [],
                "tree_candidates": [],
            }

        # Always take one fresh snapshot before authorizing ownership. This is
        # what detects the resolved↔resolved race where the old cached path
        # still exists but its frontmatter now declares a different id.
        return self.spec_resolution_snapshot().resolve_for_spawn(spec_id)

    def _resolve_from_indexes(
        self,
        catalog: dict[str, list[tuple[str, Path]]],
        tree: dict[str, list[tuple[str, Path]]],
        spec_id: str | None,
    ) -> dict[str, Any]:
        if not spec_id:
            return {
                "resolution": None,
                "source": "work_tree",
                "catalog_resolution": None,
                "tree_resolution": None,
                "catalog_candidates": [],
                "tree_candidates": [],
            }
        # Catalog-first: use the subsystem's current index, but never count a
        # row whose directory has disappeared since the index was built.
        catalog_matches = self._matches_from_index(catalog, spec_id)
        catalog_resolution = self._resolution_for_matches(catalog_matches)
        tree_matches = self._declared_matches_from_index(tree, spec_id)
        tree_resolution = self._resolution_for_matches(tree_matches)
        catalog_paths = {path for _status, path in catalog_matches}
        tree_paths = {path for _status, path in tree_matches}
        agrees = catalog_resolution == tree_resolution and catalog_paths == tree_paths
        source = "catalog" if agrees and tree_resolution == "resolved" else "work_tree"
        canonical_spec_id = (
            tree.identities[tree_matches[0][1]][0] if tree_resolution == "resolved" else None
        )

        return {
            "resolution": catalog_resolution if agrees else tree_resolution,
            "source": source,
            "catalog_resolution": catalog_resolution,
            "tree_resolution": tree_resolution,
            "catalog_candidates": self._candidate_paths(catalog_matches),
            "tree_candidates": self._candidate_paths(tree_matches),
            "canonical_spec_id": canonical_spec_id,
        }

    def _summary_has_spec_id(self, summary: dict[str, Any], spec_id: str) -> bool:
        target_aliases = set(self._spec_id_aliases(spec_id))
        raw_spec_ids = summary.get("spec_ids")
        if isinstance(raw_spec_ids, list):
            summary_ids = [str(item) for item in raw_spec_ids if item]
        elif summary.get("spec_id"):
            summary_ids = [str(summary.get("spec_id"))]
        else:
            summary_ids = []
        return any(target_aliases.intersection(self._spec_id_aliases(item)) for item in summary_ids)

    def _has_folder_match(self, spec_id: str) -> bool:
        return bool(self._matches_for_spec_id(spec_id))

    def resolution_for(self, spec_id: str | None) -> str | None:
        if not spec_id:
            return None
        return self._resolution_for_matches(self._matches_for_spec_id(spec_id))

    def _read_text(self, path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def _read_json(self, path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except Exception as exc:
            log.warning("specs epics catalog read failed path=%s: %s", path, exc)
            return []

    def _live_leaders(self, spec_id: str) -> list[dict[str, Any]]:
        leaders: list[dict[str, Any]] = []
        for summary in self.session_summaries():
            if not self._summary_has_spec_id(summary, spec_id):
                continue
            if not summary.get("online") or summary.get("parent_stream_id") is not None:
                continue
            if str(summary.get("visibility") or "default") == "hidden":
                continue
            leaders.append(
                {
                    "stream_id": str(summary.get("stream_id") or ""),
                    "provider": str(summary.get("provider") or ""),
                    "host": str(summary.get("host") or ""),
                    "display_name": str(summary.get("display_name") or summary.get("session_name") or ""),
                    "last_event_at": str(summary.get("last_event_at") or ""),
                    "handoff_from_stream_id": summary.get("handoff_from_stream_id"),
                }
            )
        leaders.sort(key=lambda item: str(item.get("last_event_at") or ""), reverse=True)
        return leaders

    def _synthetic(self, spec_id: str, reason: str) -> dict[str, Any]:
        return {
            "spec_id": spec_id,
            "synthetic": True,
            "unresolved_reason": reason,
            "lifecycle": "unresolved",
            "status": None,
            "status_unknown": False,
            "repo": None,
            "topic": None,
            "title": None,
            "frontmatter_status": None,
            "machine": None,
            "owner": None,
            "created_at": None,
            "updated_at": None,
            "completed_at": None,
            "goal_excerpt": None,
            "next_action": None,
            "blockers": None,
            "progress": dict(SYNTHETIC_SPEC_PROGRESS),
            "frontmatter_drift": False,
            "terminal_state_drift": False,
            "live_leaders": self._live_leaders(spec_id),
        }

    def _parse_folder(self, lifecycle: str, folder: Path) -> dict[str, Any]:
        # Use the bundled parser to retain the established row shape.
        # The `lifecycle` argument here is the
        # folder name — it's emitted both as `lifecycle` (legacy alias) and
        # `status` in the returned dict.
        statuses, _ = self._load_statuses()
        row = parse_work_folder(folder, lifecycle, statuses)
        row["live_leaders"] = self._live_leaders(row["spec_id"])
        return row

    @staticmethod
    def _member_matches_row(member_id: str, row: dict[str, Any]) -> bool:
        spec_id = str(row.get("spec_id") or "")
        if not member_id or not spec_id:
            return False
        if member_id == spec_id:
            return True
        if member_id == f"spec_{spec_id}":
            return True
        if member_id.startswith("work_") and member_id[len("work_"):].startswith(spec_id):
            return True
        return False

    def epic_spec_members(self, epic_id: str) -> list[str]:
        """One read-only preview expansion from the catalog; never a live binding."""
        if self.memory_root is None or not self.memory_root.is_dir():
            raise ValueError("work_index_unavailable")
        epics = self._read_json(self.memory_root / "catalog" / "epics.json")
        epic = next((row for row in epics if isinstance(row, dict) and row.get("id") == epic_id), None) \
            if isinstance(epics, list) else None
        if epic is None:
            raise ValueError("work_lane_epic_not_found")
        known = set()
        for name in ("documents.json", "archive.json"):
            documents = self._read_json(self.memory_root / "catalog" / name)
            if isinstance(documents, list):
                known.update(row["id"] for row in documents if isinstance(row, dict)
                             and row.get("type") == "spec" and isinstance(row.get("id"), str))
        return list(dict.fromkeys(value for value in epic.get("members", [])
                                  if isinstance(value, str) and value in known))

    def _load_epics(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        raw = self._read_json(self.memory_root / "catalog" / "epics.json")
        if not isinstance(raw, list):
            return []

        epics: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            members = [str(m) for m in item.get("members", []) if m]
            member_rows: list[dict[str, Any]] = []
            seen_specs: set[str] = set()
            for member_id in members:
                for row in rows:
                    if not self._member_matches_row(member_id, row):
                        continue
                    spec_id = str(row.get("spec_id") or "")
                    if not spec_id or spec_id in seen_specs:
                        continue
                    seen_specs.add(spec_id)
                    member_rows.append(
                        {
                            "spec_id": spec_id,
                            "title": row.get("title"),
                            "status": row.get("status"),
                            "repo": row.get("repo"),
                            "next_action": row.get("next_action"),
                            "live_leaders": row.get("live_leaders") or [],
                        }
                    )
            status_counts: dict[str, int] = {}
            for row in member_rows:
                status = str(row.get("status") or "unknown")
                status_counts[status] = status_counts.get(status, 0) + 1
            epics.append(
                {
                    "id": str(item.get("id") or ""),
                    "path": str(item.get("path") or ""),
                    "title": str(item.get("title") or item.get("id") or ""),
                    "summary": str(item.get("summary") or ""),
                    "status": str(item.get("status") or "backlog"),
                    "members": members,
                    "member_rows": member_rows,
                    "member_counts": status_counts,
                }
            )
        epics.sort(key=lambda entry: (str(entry.get("status") or ""), str(entry.get("id") or "")))
        return epics

    def _canonical(self, matches: list[tuple[str, Path]]) -> tuple[str, Path]:
        # Precedence comes from statuses.json `order` (lower wins). Unknown
        # status folders sort to the end (+inf) so they only win when nothing
        # else matches.
        _, name_to_order = self._load_statuses()
        return sorted(
            matches,
            key=lambda item: name_to_order.get(item[0], float("inf")),
        )[0]

    def list_specs(self, filters: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.disabled:
            return {"error": "specs_not_configured"}
        folders = self._folders_by_id()
        rows: list[dict[str, Any]] = []
        seen_folders: set[Path] = set()
        seen_collisions: set[str] = set()
        for spec_id, matches in sorted(folders.items()):
            lifecycle, folder = self._canonical(matches)
            if folder not in seen_folders:
                try:
                    rows.append(self._parse_folder(lifecycle, folder))
                except SOURCE_READ_ERRORS:
                    rows.append(self._synthetic(folder.name, "parse_error"))
                seen_folders.add(folder)
            if len(matches) > 1 and spec_id not in seen_collisions:
                rows.append(self._synthetic(spec_id, "multiple_matches"))
                seen_collisions.add(spec_id)
        live_spec_ids: set[str] = set()
        for summary in self.session_summaries():
            raw_spec_ids = summary.get("spec_ids")
            if isinstance(raw_spec_ids, list):
                live_spec_ids.update(str(item) for item in raw_spec_ids if item)
            elif summary.get("spec_id"):
                live_spec_ids.add(str(summary.get("spec_id")))
        for spec_id in sorted(spec_id for spec_id in live_spec_ids if not self._has_folder_match(spec_id)):
            rows.append(self._synthetic(spec_id, "zero_matches"))
        return {
            "specs": self._apply_filters(rows, filters or {}),
            "epics": self._load_epics(rows),
            "sync_conflict_count": self._sync_conflict_count(),
            "subsystem_state": self.state_payload(),
        }

    def _apply_filters(self, rows: list[dict[str, Any]], filters: dict[str, Any]) -> list[dict[str, Any]]:
        def ok(row: dict[str, Any]) -> bool:
            # `status` is the canonical key; `lifecycle` accepted as legacy
            # alias from clients that haven't migrated to the new field name.
            for key in ("lifecycle", "status", "repo", "machine"):
                if filters.get(key) and row.get(key) != filters[key]:
                    return False
            query = str(filters.get("search") or "").strip().lower()
            if not query:
                return True
            haystack = " ".join(
                str(row.get(key) or "")
                for key in ("spec_id", "repo", "topic", "title", "status", "machine", "owner", "goal_excerpt", "next_action")
            ).lower()
            return query in haystack

        return [row for row in rows if ok(row)]

    def get_spec(self, spec_id: str) -> dict[str, Any]:
        if self.disabled:
            return {"error": "specs_not_configured"}
        index = self._folders_by_id()
        matches = self._matches_from_index(index, spec_id)
        declared_matches = index.owners.get(spec_id, [])
        if declared_matches:
            matches = declared_matches
        if not matches:
            return {"error": "spec_not_found"}
        if len(matches) > 1 and any(identity in index.collisions for identity in self._spec_id_aliases(spec_id)):
            candidates = sorted({f"{status}:{folder.name}" for status, folder in matches})
            return {
                "error": "spec_multiple_matches",
                "error_code": "spec_id_ambiguous",
                "candidates": candidates,
            }
        lifecycle, folder = self._canonical(matches)
        parsed = self._parse_folder(lifecycle, folder)
        return {
            "summary_md": self._read_text(folder / "summary.md"),
            "spec_md": self._read_text(folder / "spec.md"),
            "parsed": parsed,
            "live_leaders": parsed["live_leaders"],
        }

    def status_card_metadata(self, spec_id: str) -> dict[str, Any]:
        """Return parsed metadata without the live-leader/session recursion."""
        if self.disabled:
            return {"error": "specs_not_configured"}
        matches = self._matches_for_spec_id(spec_id)
        if len(matches) != 1:
            return {"error": "spec_not_found" if not matches else "spec_multiple_matches"}
        lifecycle, folder = matches[0]
        cache_key = (lifecycle, str(folder))
        if self.push_enabled:
            with self._presentation_cache_lock:
                cached = self._status_card_metadata_cache.get(cache_key)
                if cached is not None:
                    return {"parsed": dict(cached)}
                statuses, _ = self._load_statuses()
                parsed = parse_work_folder(folder, lifecycle, statuses)
                metadata = {
                    "title": parsed.get("title"),
                    "updated_at": parsed.get("updated_at"),
                    "status": parsed.get("status"),
                }
                self._status_card_metadata_cache[cache_key] = metadata
                return {"parsed": dict(metadata)}
        statuses, _ = self._load_statuses()
        parsed = parse_work_folder(folder, lifecycle, statuses)
        metadata = {
            "title": parsed.get("title"),
            "updated_at": parsed.get("updated_at"),
            "status": parsed.get("status"),
        }
        return {"parsed": dict(metadata)}


    def statuses_payload(self) -> list[dict[str, Any]]:
        """Public statuses array for inclusion in specs.capabilities.

        Returns a copy so callers can't mutate the cached list.
        """
        statuses, _ = self._load_statuses()
        return [dict(s) for s in statuses]
