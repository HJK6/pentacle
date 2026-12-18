"""Check independent discovery and parse a real two-document observation."""
import importlib.util
import json
from pathlib import Path

import pytest

from _shared import specs_parser
from _shared.work_goals import MOVING
from work_owed import DISPOSITION_STATUSES


def test_wait_discovery_and_classification(tmp_path):
    root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location("ci_work", root / ".github/ci/hermetic_python/specs_parser.py")
    ci = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ci)
    statuses = json.loads((root / "process/work/statuses.json").read_text())["statuses"]
    names = [item["name"] for item in statuses]
    for parser in (ci, specs_parser):
        assert [item["name"] for item in parser.DEFAULT_STATUSES] == names
    assert "waiting" not in MOVING and "waiting" in DISPOSITION_STATUSES
    folder = tmp_path / "work/waiting/demo__sample"
    folder.mkdir(parents=True)
    (folder / "spec.md").write_text("---\nid: spec_demo__sample\ntitle: Demo\nstatus: waiting\n---\n")
    fields = dict(wait_set_at="2027-01-01T13:00:00Z", wait_until="2027-01-08T13:30:00Z", wait_reason="Observe.")
    (folder / "summary.md").write_text("---\nstatus: waiting\n" + "".join(f"{k}: '{v}'\n" for k,v in fields.items())
                                       + "---\n**Next action** — Compare counts.\n")
    for parser in (ci, specs_parser):
        result = parser.parse_work_folder(folder, "waiting", statuses)
        assert not result["status_unknown"] and fields.items() <= result.items()
    assert fields.items() <= specs_parser.parse_work_facts((folder / "spec.md").read_text(),
        (folder / "summary.md").read_text(), "waiting").items()


def test_wait_reports_require_one_qualified_item():
    from work_waits import report_specs

    spec, other = "spec_demo__one", "spec_demo__two"
    usage = {"attribution": {"mode": "exclusive_primary", "spec_id": spec}}
    for encode in (lambda value: value, json.dumps):
        report = {"usage_snapshot": encode(usage)}
        assert report_specs(report) == set()
        for invalid in (None, [], "bad", [None], [{}], [" "], ["invalid"], [spec, other], [other, spec]):
            assert report_specs(dict(report, provenance_qualified_spec_ids=encode(invalid))) == set()
        assert report_specs(dict(report, provenance_qualified_spec_ids=encode([other]))) == {other}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["error", "aborted"])
async def test_wait_scope_at_report_acceptance_and_replay(tmp_path, monkeypatch, status):
    from test_release_accountability import _commission, _lead
    from test_report_status_freshness import Fixture, OTHER, SPEC
    from work_waits import event_since, report_specs

    monkeypatch.setenv("PENTACLE_MEMORY_ROOT", str(tmp_path))
    f = Fixture(tmp_path)
    try:
        await f.scan()
        for n, specs in enumerate(([SPEC, OTHER], [OTHER, SPEC], [OTHER], [SPEC])):
            observer = f"observer-{n}"
            await _lead(f, observer, specs, _commission(*specs))
            f.clock += 1
            await f.report(observer, observer, status=status, reason="Input unavailable.")
            report = await f.store.get_report(observer)
            assert report["usage_snapshot"]["attribution"] == {"mode": "exclusive_primary", "spec_id": specs[0]}
            assert set(report["provenance_qualified_spec_ids"]) == set(specs)
            assert report_specs(report) == (set(specs) if len(specs) == 1 else set())
            event = await f.store.read_feature(lambda conn: event_since(conn, SPEC, f.clock, {}))
            assert bool(event) == (specs == [SPEC])
    finally:
        f.store.stop()
