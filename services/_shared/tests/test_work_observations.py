"""Synthetic discovery, settled quality, and monotonic material revisions."""
import os
import time
from pathlib import Path

import pytest

from _shared.specs_service import SpecsSubsystem
from _shared.work_observations import advance_observation

ID = "spec_demo__bridge"


def write_item(root, status="in_progress", slug="demo__bridge", checked=False):
    folder = root / "work" / status / slug
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "spec.md").write_text(
        f"---\nid: {ID}\ntitle: Bridge\n---\n## Acceptance Criteria\n- [{'x' if checked else ' '}] Assemble.\n")
    (folder / "summary.md").write_text("**Next action** — Test the span.\n")
    return folder


def subsystem(root, monkeypatch):
    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(root))
    return SpecsSubsystem(session_summaries=lambda: [], changed_callback=lambda ids: None, debounce_s=0)


def test_declared_identity_after_move_and_duplicate(tmp_path, monkeypatch):
    folder = write_item(tmp_path)
    service = subsystem(tmp_path, monkeypatch)
    assert service.scan_work_observations()["candidates"][ID][0]["facts"]["status"] == "in_progress"
    target = tmp_path / "work" / "completed" / "renamed_folder"
    target.parent.mkdir()
    folder.rename(target)
    result = service.scan_work_observations()
    assert result["candidates"][ID][0]["facts"]["status"] == "completed"
    write_item(tmp_path, slug="other")
    assert len(service.scan_work_observations()["candidates"][ID]) == 2


def test_artifacts_and_symlinks_are_never_read(tmp_path, monkeypatch):
    folder = write_item(tmp_path)
    write_item(tmp_path, status="_artifacts", slug="trap")
    write_item(folder, status="completed", slug="nested")
    artifact = folder / "_artifacts"
    artifact.mkdir()
    (artifact / "spec.md").write_text("broken secret-looking placeholder")
    (tmp_path / "work" / "in_progress" / "link").symlink_to(folder, target_is_directory=True)
    original = Path.read_bytes
    def guarded(path, *args, **kwargs):
        assert "_artifacts" not in path.parts
        assert "nested" not in path.parts
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_bytes", guarded)
    result = subsystem(tmp_path, monkeypatch).scan_work_observations()
    assert len(result["candidates"][ID]) == 1


def test_root_absent_restored_and_error_classification(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    service = subsystem(root, monkeypatch)
    assert service.scan_work_observations()["available"] is False
    folder = write_item(root)
    assert service.scan_work_observations()["available"] is True
    (folder / "spec.md").write_text("---\nid: [broken\n---\n")
    result = service.scan_work_observations()
    assert result["available"] is True
    assert result["errors"][str(folder)]["quality"] == "error"


def test_split_write_and_conflict_keep_quality_stale(tmp_path, monkeypatch):
    folder = write_item(tmp_path)
    service = subsystem(tmp_path, monkeypatch)
    service.debounce_s = 5
    assert service.scan_work_observations()["candidates"][ID][0]["quality"] == "stale"
    service.debounce_s = 0
    (folder / "spec.sync-conflict-fixture.md").write_text("do not read")
    assert service.scan_work_observations()["candidates"][ID][0]["quality"] == "stale"


def test_permission_error_and_inflight_yaml_write_are_distinguished(tmp_path, monkeypatch):
    folder = write_item(tmp_path)
    service = subsystem(tmp_path, monkeypatch)
    read_bytes = Path.read_bytes
    def deny(path, *args, **kwargs):
        if path == folder / "summary.md":
            raise PermissionError("synthetic permission failure")
        return read_bytes(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", deny)
        result = service.scan_work_observations()
        assert result["errors"][str(folder)]["quality"] == "error"
    (folder / "spec.md").write_text("---\nid: [in flight\n")
    service.debounce_s = 30
    result = service.scan_work_observations()
    assert result["errors"][str(folder)]["quality"] == "stale"
    service.debounce_s = 0
    assert service.scan_work_observations()["errors"][str(folder)]["quality"] == "error"


def candidate(checked=0, status="completed"):
    return {"quality": "fresh", "path": "work/completed/demo__bridge", "source_hash": str((checked, status)),
            "facts": {"title": "Bridge", "status": status, "terminal": status if status == "completed" else None,
                      "ac_checked": checked, "ac_total": 1, "estimate": None,
                      "status_text": "Ready", "next_action_text": "Review"}}


def advance(prior, value, now, sweep=True):
    return advance_observation(ID, prior, value, now=now, settle_s=300, sweep=sweep)


def test_material_a_b_a_b_revision_and_no_stale_events():
    record, change = advance(None, candidate(), 1000)
    assert record["member"]["obs_rev"] == 1 and change is None
    for rev, count in ((2, 1), (3, 0), (4, 1)):
        record, change = advance(record, candidate(count), 1000 + rev)
        assert change["obs_rev"] == rev
        replay, event = advance(record, candidate(count), 1100 + rev)
        assert replay["member"]["obs_rev"] == rev and event is None
        assert replay["member"]["source_changed_at"] == record["member"]["source_changed_at"]
        stale, event = advance(record, {"quality": "stale"}, 1200 + rev)
        assert stale["member"]["obs_rev"] == rev and event is None


def test_missing_duplicate_settle_restart_and_restore():
    import json
    for bad in ("missing", "ambiguous"):
        record, _ = advance(None, candidate(1), 1000)
        record, _ = advance(record, {"quality": bad}, 1001)
        assert record["member"]["observation"]["quality"] == "stale"
        assert record["member"]["terminal"] == "completed"
        record = json.loads(json.dumps(record))  # persistent representation survives restart
        record, _ = advance(record, {"quality": bad}, 1302, sweep=False)
        assert record["member"]["observation"]["quality"] == "stale"  # callbacks are not sweeps
        record, change = advance(record, {"quality": bad}, 1303)
        assert record["member"]["status"] == bad and record["member"]["terminal"] is None
        assert record["member"]["observation"]["observed_at"].endswith("Z")
        record, change = advance(record, candidate(1), 1304)
        assert record["member"]["observation"]["quality"] == "fresh"
        assert record["member"]["terminal"] == "completed" and record["member"]["obs_rev"] == 1
        assert change is None


def test_error_preserves_last_good_and_does_not_settle_missing():
    record, _ = advance(None, candidate(1), 1000)
    for now in (1001, 2000):
        record, change = advance(record, {"quality": "error", "error": "work_yaml_invalid"}, now)
        assert record["member"]["terminal"] == "completed" and change is None
        assert record["member"]["observation"]["quality"] == "error"


def test_epic_preview_expands_only_specs_once(tmp_path, monkeypatch):
    import json
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    (catalog / "epics.json").write_text(json.dumps([{"id": "epic_demo", "members": [
        ID, "work_demo__bridge", ID, "spec_demo__archived", "spec_demo__unknown"]}]))
    (catalog / "documents.json").write_text(json.dumps([{"id": ID, "type": "spec"},
                                                        {"id": "work_demo__bridge", "type": "work"}]))
    (catalog / "archive.json").write_text(json.dumps([{"id": "spec_demo__archived", "type": "spec"}]))
    service = subsystem(tmp_path, monkeypatch)
    before = [(p.name, p.read_bytes()) for p in catalog.iterdir()]
    assert service.epic_spec_members("epic_demo") == [ID, "spec_demo__archived"]
    assert [(p.name, p.read_bytes()) for p in catalog.iterdir()] == before


def test_watcher_ignores_its_own_file_reads(tmp_path, monkeypatch):
    from types import SimpleNamespace
    folder = write_item(tmp_path)
    service = subsystem(tmp_path, monkeypatch)
    service.push_enabled = True
    for kind in ("opened", "closed_no_write", "accessed"):
        service._on_fs_event(SimpleNamespace(event_type=kind, src_path=str(folder / "spec.md"), dest_path=None))
    assert service._pending_spec_ids == set()
    assert service._debounce_timer is None


def test_exemption_and_date_are_material_last_good_facts():
    initial = candidate(status="in_progress")
    initial["facts"]["estimate_exempt"] = False
    record, _ = advance(None, initial, 1000)
    exempt = candidate(status="in_progress")
    exempt["facts"]["estimate_exempt"] = True
    exempt["source_hash"] = "exempt"
    record, change = advance(record, exempt, 1001)
    assert record["member"]["obs_rev"] == 2
    assert change["prior"]["estimate_exempt"] is False and change["next"]["estimate_exempt"] is True
    for quality in ("stale", "error"):
        stale, change = advance(record, {"quality": quality}, 1002)
        assert stale["member"]["estimate"] is None and stale["member"]["estimate_exempt"] is True
        assert stale["member"]["obs_rev"] == 2 and change is None
    same, change = advance(record, exempt, 1003)
    assert same["member"]["obs_rev"] == 2 and change is None
    numeric = candidate(status="in_progress")
    numeric["facts"].update(estimate_exempt=False, estimate={"p25": 2, "p75": 4, "median": 3,
                           "as_of": "2026-10-09", "provisional": False})
    record, _ = advance(record, numeric, 1004)
    numeric["facts"]["estimate"]["as_of"] = "2026-10-10"
    record, change = advance(record, numeric, 1005)
    assert record["member"]["obs_rev"] == 4 and change["next"]["estimate"]["as_of"] == "2026-10-10"


def test_legacy_observation_defaults_nonexempt_without_spurious_revision():
    record, _ = advance(None, candidate(), 1000)
    assert record["member"]["estimate_exempt"] is False
    candidate_now = candidate()
    candidate_now["facts"]["estimate_exempt"] = False
    record, change = advance(record, candidate_now, 1001)
    assert record["member"]["obs_rev"] == 1 and change is None


def test_explicit_scanner_never_resolves_environment_root(tmp_path, monkeypatch):
    from _shared import specs_service
    root = tmp_path / "chosen"
    write_item(root)
    def forbidden():
        raise AssertionError("explicit root called environment resolution")
    monkeypatch.setattr(specs_service, "_resolve_specs_memory_root", forbidden)
    service = SpecsSubsystem(memory_root=root, session_summaries=lambda: [], changed_callback=lambda ids: None, debounce_s=0)
    assert service.scan_work_observations()["candidates"][ID][0]["quality"] == "fresh"
    (root / "work" / "statuses.json").write_text('{"statuses":[{"name":"../../escape","order":1}]}')
    result = service.scan_work_observations()
    assert not result["available"] and not result["candidates"]


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("filename", ["spec.md", "summary.md"])
def test_work_scan_rechecks_bytes_when_all_metadata_matches(tmp_path, monkeypatch, explicit, filename):
    folder = write_item(tmp_path)
    service = subsystem(tmp_path, monkeypatch) if not explicit else SpecsSubsystem(
        memory_root=tmp_path, session_summaries=lambda: [], changed_callback=lambda ids: None, debounce_s=0)
    paths = [folder / name for name in ("spec.md", "summary.md")]
    identity_fingerprint = service._identity_fingerprint
    fingerprints = {path: identity_fingerprint(path) for path in paths}
    # Model a filesystem timestamp tick; the actual files and parser remain real.
    monkeypatch.setattr(service, "_identity_fingerprint", lambda path, **kwargs:
                        fingerprints[path] if path in fingerprints else identity_fingerprint(path, **kwargs))
    now = max(path.stat().st_mtime for path in paths) + 1
    baseline = service.scan_work_observations(now=now)["candidates"][ID][0]
    assert baseline["quality"] == "fresh"
    path = folder / filename
    original = path.read_text()
    changed = original.replace("[ ]", "[x]") if filename == "spec.md" else original.replace("Test", "Ship")
    assert changed != original and len(changed.encode()) == len(original.encode())
    field = "ac_checked" if filename == "spec.md" else "next_action_text"
    values = [1, 0, 1] if filename == "spec.md" else ["Ship the span.", "Test the span.", "Ship the span."]
    for revision, (text, value) in enumerate(zip((changed, original, changed), values), 1):
        path.write_text(text)
        candidate = service.scan_work_observations(now=now + revision)["candidates"][ID][0]
        assert candidate["quality"] == "fresh"
        assert candidate["facts"][field] == value
    assert baseline["facts"][field] != values[-1]


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("failure", ["read_error", "decode_error", "yaml_error", "symlink"])
def test_cached_work_facts_cannot_hide_failed_current_capture(tmp_path, monkeypatch, explicit, failure):
    from _shared import specs_service
    folder = write_item(tmp_path)
    service = subsystem(tmp_path, monkeypatch) if not explicit else SpecsSubsystem(
        memory_root=tmp_path, session_summaries=lambda: [], changed_callback=lambda ids: None, debounce_s=0)
    now = max((folder / name).stat().st_mtime for name in ("spec.md", "summary.md")) + 1
    assert service.scan_work_observations(now=now)["candidates"][ID][0]["quality"] == "fresh"
    if failure == "read_error":
        source_type = specs_service._BoundedSource if explicit else Path
        original_read = source_type.read_bytes
        def deny_summary(source, *args, **kwargs):
            if source.name == "summary.md":
                raise PermissionError("synthetic current capture failure")
            return original_read(source, *args, **kwargs)
        monkeypatch.setattr(source_type, "read_bytes", deny_summary)
    elif failure == "decode_error":
        (folder / "summary.md").write_bytes(b"\xff")
    elif failure == "symlink":
        outside = tmp_path / "outside.md"
        outside.write_text("untrusted fixture")
        (folder / "summary.md").unlink()
        (folder / "summary.md").symlink_to(outside)
    else:
        (folder / "spec.md").write_text("---\nid: [broken\n---\n")
    result = service.scan_work_observations(now=now + 1)
    assert ID not in result["candidates"]
    assert result["errors"][str(folder)]["quality"] == "error"


@pytest.mark.parametrize("explicit", [False, True])
def test_cached_work_facts_reject_a_source_change_during_capture(tmp_path, monkeypatch, explicit):
    from _shared import specs_service
    folder = write_item(tmp_path)
    service = subsystem(tmp_path, monkeypatch) if not explicit else SpecsSubsystem(
        memory_root=tmp_path, session_summaries=lambda: [], changed_callback=lambda ids: None, debounce_s=0)
    path = folder / "summary.md"
    now = max((folder / name).stat().st_mtime for name in ("spec.md", "summary.md")) + 30
    assert service.scan_work_observations(now=now)["candidates"][ID][0]["quality"] == "fresh"
    original_stat = path.stat()
    source_type = specs_service._BoundedSource if explicit else Path
    original_read = source_type.read_bytes
    def changed_after_read(source, *args, **kwargs):
        content = original_read(source, *args, **kwargs)
        if source.name == "summary.md":
            path.write_text("**Next action** — Ship the span.\n")
            os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns + 10_000_000_000))
        return content
    with monkeypatch.context() as patch:
        patch.setattr(source_type, "read_bytes", changed_after_read)
        candidate = service.scan_work_observations(now=now + 1)["candidates"][ID][0]
        assert candidate["quality"] == "stale" and candidate["error"] == "work_files_unsettled"
    restored = service.scan_work_observations(now=now + 2)["candidates"][ID][0]
    assert restored["quality"] == "fresh" and restored["facts"]["next_action_text"] == "Ship the span."


@pytest.mark.parametrize("explicit", [False, True])
def test_cached_work_facts_still_require_quiet_current_files(tmp_path, monkeypatch, explicit):
    folder = write_item(tmp_path)
    service = subsystem(tmp_path, monkeypatch) if not explicit else SpecsSubsystem(
        memory_root=tmp_path, session_summaries=lambda: [], changed_callback=lambda ids: None, debounce_s=0)
    now = max((folder / name).stat().st_mtime for name in ("spec.md", "summary.md"))
    assert service.scan_work_observations(now=now + 1)["candidates"][ID][0]["quality"] == "fresh"
    future = service.scan_work_observations(now=now - 1)["candidates"][ID][0]
    assert future["quality"] == "stale" and future["error"] == "work_files_unsettled"
    assert service.scan_work_observations(now=now + 2)["candidates"][ID][0]["quality"] == "fresh"


@pytest.mark.parametrize("explicit", [False, True])
def test_cached_work_facts_follow_atomic_file_replacement(tmp_path, monkeypatch, explicit):
    folder = write_item(tmp_path)
    service = subsystem(tmp_path, monkeypatch) if not explicit else SpecsSubsystem(
        memory_root=tmp_path, session_summaries=lambda: [], changed_callback=lambda ids: None, debounce_s=0)
    path = folder / "spec.md"
    now = max((folder / name).stat().st_mtime for name in ("spec.md", "summary.md")) + 1
    baseline = service.scan_work_observations(now=now)["candidates"][ID][0]
    replacement = folder / ".replacement"
    replacement.write_text(path.read_text().replace("[ ]", "[x]"))
    replacement.replace(path)
    changed = service.scan_work_observations(now=now + 1)["candidates"][ID][0]
    assert baseline["facts"]["ac_checked"] == 0 and changed["facts"]["ac_checked"] == 1
    assert changed["quality"] == "fresh"


@pytest.mark.parametrize("explicit", [False, True])
def test_work_scan_reuses_unchanged_and_invalidates_one_folder(tmp_path, monkeypatch, explicit):
    from _shared import specs_service, work_observations
    first = write_item(tmp_path)
    second = write_item(tmp_path, slug="demo__other")
    service = subsystem(tmp_path, monkeypatch) if not explicit else SpecsSubsystem(
        memory_root=tmp_path, session_summaries=lambda: [], changed_callback=lambda ids: None, debounce_s=0)
    reads, parses, yaml_reads = [], [], []
    source_type = specs_service._BoundedSource if explicit else Path
    original_read = source_type.read_bytes
    original_parse = work_observations.parse_work_facts
    original_yaml = work_observations.load_frontmatter
    def counted_read(source, *args, **kwargs):
        reads.append(source.name)
        return original_read(source, *args, **kwargs)
    def counted_parse(*args, **kwargs):
        parses.append(args)
        return original_parse(*args, **kwargs)
    def counted_yaml(*args, **kwargs):
        yaml_reads.append(args)
        return original_yaml(*args, **kwargs)
    monkeypatch.setattr(source_type, "read_bytes", counted_read)
    monkeypatch.setattr(work_observations, "parse_work_facts", counted_parse)
    monkeypatch.setattr(work_observations, "load_frontmatter", counted_yaml)
    before = service.scan_work_observations()["candidates"]
    assert len(reads) == 4 and len(parses) == len(yaml_reads) == 2
    reads.clear(); parses.clear(); yaml_reads.clear()
    assert service.scan_work_observations()["candidates"] == before
    assert len(reads) == 4 and parses == yaml_reads == []
    # Change content with the same size and restored mtime: ctime must invalidate.
    path = first / "spec.md"
    old = path.stat()
    # Linux can assign the same ctime to writes within one clock tick.
    time.sleep(0.02)
    path.write_text(path.read_text().replace("[ ]", "[x]"))
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert path.stat().st_ctime_ns != old.st_ctime_ns
    reads.clear(); parses.clear(); yaml_reads.clear()
    changed = service.scan_work_observations()["candidates"]
    assert len(reads) == 4 and len(parses) == len(yaml_reads) == 1
    assert sorted(c["facts"]["ac_checked"] for c in changed[ID]) == [0, 1]
    # Returned facts cannot mutate the cached value.
    changed[ID][0]["facts"]["ac_checked"] = 99
    reads.clear(); parses.clear(); yaml_reads.clear()
    assert sorted(c["facts"]["ac_checked"] for c in service.scan_work_observations()["candidates"][ID]) == [0, 1]
    assert len(reads) == 4 and parses == yaml_reads == []
    second.rename(tmp_path / "removed")
    assert len(service.scan_work_observations()["candidates"][ID]) == 1
    assert second not in service._work_observation_cache


@pytest.mark.parametrize("explicit", [False, True])
def test_work_scan_cache_checks_summary_conflicts_and_quiet_window(tmp_path, monkeypatch, explicit):
    folder = write_item(tmp_path)
    service = subsystem(tmp_path, monkeypatch) if not explicit else SpecsSubsystem(
        memory_root=tmp_path, session_summaries=lambda: [], changed_callback=lambda ids: None, debounce_s=0)
    service.debounce_s = 5
    now = max((folder / name).stat().st_mtime for name in ("spec.md", "summary.md"))
    assert service.scan_work_observations(now=now)["candidates"][ID][0]["quality"] == "stale"
    assert service.scan_work_observations(now=now + 6)["candidates"][ID][0]["quality"] == "fresh"
    conflict = folder / "spec.sync-conflict-fixture.md"
    conflict.write_text("unread")
    assert service.scan_work_observations(now=now + 6)["candidates"][ID][0]["error"] == "work_sync_conflict"
    conflict.unlink()
    assert service.scan_work_observations(now=now + 6)["candidates"][ID][0]["quality"] == "fresh"
    (folder / "summary.md").write_text("**Next action** — A different next step.\n")
    result = service.scan_work_observations(now=now + 6)
    assert result["candidates"][ID][0]["facts"]["next_action_text"] == "A different next step."
    (folder / "summary.md").unlink()
    result = service.scan_work_observations(now=now + 6)
    assert ID not in result["candidates"]
    assert result["errors"][str(folder)]["quality"] == "missing"


def _set_pair_goals(folder, spec_goal, summary_goal):
    spec = folder / "spec.md"
    spec.write_text(spec.read_text().replace("title: Bridge\n", f"title: Bridge\nepic: {spec_goal}\n"))
    summary = folder / "summary.md"
    summary.write_text(f"---\nepic: {summary_goal}\n---\n" + summary.read_text())


def test_fresh_duplicate_pairs_contribute_each_scope_without_reopening(tmp_path, monkeypatch):
    from _shared.specs_service import _BoundedSource

    first = write_item(tmp_path)
    second = write_item(tmp_path, slug="demo__other")
    _set_pair_goals(first, "epic_first", "epic_first")
    _set_pair_goals(second, "epic_second", "epic_second")
    service = SpecsSubsystem(memory_root=tmp_path, session_summaries=lambda: [],
                             changed_callback=lambda ids: None, debounce_s=0)
    opened = []
    original = _BoundedSource.read_bytes

    def counted(source, **kwargs):
        opened.append(source.name)
        return original(source, **kwargs)

    monkeypatch.setattr(_BoundedSource, "read_bytes", counted)
    scan = service.scan_work_observations()
    assert sorted(opened) == ["spec.md", "spec.md", "summary.md", "summary.md"]
    assert scan["uncertain_work_goals"] == ["epic_first", "epic_second"]


@pytest.mark.parametrize(("condition", "expected"), [
    ("partial", ["epic_first"]), ("stale", ["epic_first"]), ("mismatched", ["epic_first", "epic_second"]),
])
def test_unsettled_goal_pairs_keep_declared_scopes_uncertain(tmp_path, condition, expected):
    folder = write_item(tmp_path)
    _set_pair_goals(folder, "epic_first", "epic_second" if condition == "mismatched" else "epic_first")
    service = SpecsSubsystem(memory_root=tmp_path, session_summaries=lambda: [],
                             changed_callback=lambda ids: None, debounce_s=5 if condition == "stale" else 0)
    if condition == "partial":
        (folder / "spec.md").unlink()
    now = max(path.stat().st_mtime for path in folder.iterdir()) + 1
    assert service.scan_work_observations(now=now)["uncertain_work_goals"] == expected
