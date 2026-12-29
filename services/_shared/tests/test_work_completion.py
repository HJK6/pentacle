"""Finished work has resolved checks: the public workspace commands and the work checkpoint."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from _shared import acceptance
from _shared.work_checkpoint import work_checkpoint

ROOT = Path(__file__).resolve().parents[3]
CASES = json.loads((ROOT / "pentacle-chat-core/tests/fixtures/acceptance-cases.json").read_text())["cases"]
ITEM, SPEC_ID = "example-app__checked_change", "spec_example_app__checked_change"
AFTER, BEFORE = acceptance.RULE_START.isoformat(), "2026-12-01"
OPEN = "## Acceptance Criteria\n- [ ] One\n- [ ] Two\n- [ ] Three\n"
DONE = "## Acceptance Criteria\n- [x] One\n- [x] Two\n- [ ] Three (waived: no phone part)\n"


class Kit:
    """A clean copy of the public workspace. No agent-orch command is on the path."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "process"
        shutil.copytree(ROOT / "process", self.root, ignore=shutil.ignore_patterns("__pycache__", ".venv"))

    def run(self, script, *arguments, **env):
        return subprocess.run([sys.executable, str(self.root / "scripts" / script), *arguments], cwd=self.root,
                              text=True, capture_output=True, env={"PATH": "/usr/bin:/bin", **env})

    def item(self, checks, *, retro="## Retro\n\n- One lesson.\n"):
        made = self.run("new_work_item.py", "example-app", "checked_change", "--title", "Checked change",
                        "--summary", "Synthetic work.", "--status", "in_progress", "--owner", "maintainer")
        assert made.returncode == 0, made.stderr
        spec = self.folder("in_progress") / "spec.md"
        text = spec.read_text()
        spec.write_text(re.sub(r"## Acceptance Criteria.*?(?=^## Estimate)", lambda _: checks + "\n", text, flags=re.S | re.M)
                        + "\n" + retro)
        return spec

    def folder(self, status):
        return self.root / "work" / status / ITEM

    def move_by_hand(self, completed_at):
        """The documented manual move of the former kit."""
        self.folder("in_progress").rename(self.folder("completed"))
        for name in ("spec.md", "summary.md"):
            path = self.folder("completed") / name
            text = path.read_text().replace("status: in_progress\n", f"status: completed\ncompleted_at: '{completed_at}'\n", 1)
            path.write_text(text.replace("work/in_progress/", "work/completed/", 1))

    def validate(self, *arguments, **env):
        assert self.run("generate_catalog.py").returncode == 0
        results = [self.run("validate_memory_v2.py", *mode, *arguments, **env) for mode in ((), ("--source-only",))]
        assert results[0].returncode == results[1].returncode
        assert all("acceptance" in r.stderr for r in results) or not any("acceptance" in r.stderr for r in results)
        return results[0]

    def tree(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in sorted(self.root.rglob("*")) if path.is_file() and "__pycache__" not in path.parts}


@pytest.fixture
def kit(tmp_path, monkeypatch):
    monkeypatch.delenv("PENTACLE_COMPLETION_CHECKS", raising=False)
    return Kit(tmp_path)


def test_an_open_item_is_refused_named_and_completed_after_the_repair(kit):
    spec = kit.item(OPEN)
    before = kit.tree()
    refused = kit.run("complete_work_item.py", ITEM)
    assert refused.returncode == 1 and kit.tree() == before
    said = refused.stderr
    assert "Nothing was changed" in said and ITEM in said and "3 acceptance checks are not resolved" in said
    line = spec.read_text().splitlines().index("- [ ] One") + 1
    assert f"line {line} “One” is open" in said and "(waived: why it does not apply)" in said
    spec.write_text(spec.read_text().replace(OPEN, DONE))
    done = kit.run("complete_work_item.py", ITEM)
    assert done.returncode == 0, done.stderr
    assert not kit.folder("in_progress").exists() and not list(kit.root.glob(".completing-*"))
    for name in ("spec.md", "summary.md"):
        text = (kit.folder("completed") / name).read_text()
        assert "status: completed\n" in text and f"source_path: work/completed/{ITEM}/{name}\n" in text
        assert "completed_at: '" in text
    assert kit.validate().returncode == 0
    again = kit.run("complete_work_item.py", ITEM)
    assert again.returncode == 1 and "already in work/completed/" in again.stderr


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_the_command_and_the_validator_judge_every_shared_case_alike(kit, case):
    if case["error"] == "unclosed":
        pytest.skip("An open fence also hides the Retro section; the parser cases cover it.")
    kit.item(case["text"])
    before = kit.tree()
    result = kit.run("complete_work_item.py", ITEM, "--date", AFTER)
    if case["complete"]:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == 1 and "Nothing was changed" in result.stderr and kit.tree() == before
        kit.move_by_hand(AFTER)
    checked = kit.validate()
    assert (checked.returncode == 0) is case["complete"], checked.stderr
    assert (f"{ITEM.replace('-', '_')}: " in checked.stderr) is not case["complete"]


def test_a_missing_retro_and_a_wrong_name_change_nothing(kit):
    kit.item(DONE, retro="")
    before = kit.tree()
    for arguments, words in [((ITEM,), "no Retro section"), (("example-app__other",), "No open work item"),
                             (("../" + ITEM,), "not a path"), ((ITEM, "--date", "soon"), "not a date")]:
        result = kit.run("complete_work_item.py", *arguments)
        assert result.returncode == 1 and words in result.stderr, result.stderr
    assert kit.tree() == before


STOP = """
import pathlib, sys
sys.path.insert(0, {scripts!r}); sys.argv = ["complete_work_item.py", {item!r}]
import complete_work_item as command
real, seen = pathlib.Path.rename, []
def rename(self, target):
    seen.append(target)
    if len(seen) == {stop}: {action}
    return real(self, target)
pathlib.Path.rename = rename
command.main()
"""


@pytest.mark.parametrize("action", ["raise KeyboardInterrupt", "import os; os._exit(9)"])
@pytest.mark.parametrize("stop", [1, 2])
def test_a_stopped_run_never_leaves_half_a_move(kit, stop, action):
    kit.item(DONE)
    before = kit.tree()
    code = STOP.format(scripts=str(kit.root / "scripts"), item=ITEM, stop=stop, action=action)
    halted = subprocess.run([sys.executable, "-c", code], cwd=kit.root, capture_output=True, text=True)
    assert halted.returncode != 0 and not kit.folder("completed").exists()
    if "Keyboard" in action:
        assert kit.tree() == before
    done = kit.run("complete_work_item.py", ITEM)  # The next run puts a killed one back and finishes.
    assert done.returncode == 0, done.stderr
    assert kit.folder("completed").is_dir() and not kit.folder("in_progress").exists()
    assert not list(kit.root.glob(".completing-*"))


def test_old_records_warn_and_later_ones_fail(kit):
    kit.item(OPEN)
    kit.move_by_hand(BEFORE)
    old = kit.validate()
    assert old.returncode == 0 and "1 older completed item(s) have unresolved acceptance checks" in old.stderr
    assert SPEC_ID not in old.stderr and SPEC_ID in kit.validate("--list-unresolved").stderr
    checkpoint = work_checkpoint(SPEC_ID, root=kit.root)
    assert SPEC_ID in checkpoint["warnings"][0] and "acceptance_unresolved" not in str(checkpoint["deficiencies"])
    for path in kit.folder("completed").glob("*.md"):
        path.write_text(path.read_text().replace(BEFORE, AFTER))
    late = kit.validate()
    assert late.returncode == 1 and f"{SPEC_ID}: 3 acceptance checks are not resolved" in late.stderr
    checkpoint = work_checkpoint(SPEC_ID, root=kit.root)
    assert checkpoint["state"] == "invalid" and "warnings" not in checkpoint
    assert "acceptance_unresolved" in [row["code"] for row in checkpoint["deficiencies"]]


def test_one_setting_turns_the_rule_off(kit, monkeypatch):
    kit.item(OPEN)
    done = kit.run("complete_work_item.py", ITEM, "--date", AFTER, PENTACLE_COMPLETION_CHECKS="off")
    assert done.returncode == 0, done.stderr
    assert kit.validate(PENTACLE_COMPLETION_CHECKS="off").returncode == 0
    monkeypatch.setenv("PENTACLE_COMPLETION_CHECKS", "off")
    assert "acceptance_unresolved" not in str(work_checkpoint(SPEC_ID, root=kit.root)["deficiencies"])


def test_open_and_dropped_items_keep_their_lifecycle(kit):
    kit.item(OPEN)
    assert kit.validate().returncode == 0
    kit.folder("in_progress").rename(kit.folder("deprecated"))
    for path in kit.folder("deprecated").glob("*.md"):
        path.write_text(path.read_text().replace("status: in_progress", "status: deprecated", 1)
                        .replace("work/in_progress/", "work/deprecated/", 1))
    assert kit.validate().returncode == 0
