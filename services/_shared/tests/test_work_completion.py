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
    refused = kit.run("complete_work_item.py", ITEM, "--date", AFTER)
    assert refused.returncode == 1 and kit.tree() == before
    said = refused.stderr
    assert "Nothing was changed" in said and ITEM in said and "3 acceptance checks are not resolved" in said
    line = spec.read_text().splitlines().index("- [ ] One") + 1
    assert f"line {line} “One” is open" in said and "(waived: <reason>)" in said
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
import os, sys
sys.path.insert(0, {scripts!r}); sys.argv = ["complete_work_item.py", {item!r}, "--date", {date!r}]
import complete_work_item as command
from pathlib import Path
swap, rename, seen = os.replace, Path.rename, []
def act(name):
    seen.append(name)
    if len(seen) == {stop}: {action}
def swapped(source, target):
    act("swap"); return swap(source, target)
def renamed(self, target):
    act("rename"); return rename(self, target)
os.replace, Path.rename = swapped, renamed
command.main()
"""


def halted(kit, stop, action):
    code = STOP.format(scripts=str(kit.root / "scripts"), item=ITEM, date=AFTER, stop=stop, action=action)
    return subprocess.run([sys.executable, "-c", code], cwd=kit.root, capture_output=True, text=True)


def bodies(folder):
    return {path.name: path.read_text().split("---\n", 2)[2] for path in sorted(folder.glob("*.md"))}


@pytest.mark.parametrize("action", ["raise KeyboardInterrupt", "os._exit(9)"])
@pytest.mark.parametrize("stop", [1, 2, 3])
def test_a_stopped_run_keeps_the_whole_item_in_one_visible_place(kit, stop, action):
    kit.item(DONE)
    before, extra = bodies(kit.folder("in_progress")), kit.folder("in_progress") / "log.md"
    extra.write_text("---\nid: x\n---\nKept.\n")
    before["log.md"] = "Kept.\n"
    assert halted(kit, stop, action).returncode != 0
    assert bodies(kit.folder("in_progress")) == before and not kit.folder("completed").exists()
    half = [path.name for path in kit.folder("in_progress").glob("*.md") if "status: completed" in path.read_text()]
    assert len(half) == stop - 1
    if half:  # The validator says so until the command is run again.
        assert "example_app__checked_change" in kit.validate().stderr
    done = kit.run("complete_work_item.py", ITEM)
    assert done.returncode == 0, done.stderr
    assert not list(kit.root.glob(".completing-*"))
    assert bodies(kit.folder("completed")) == before and not kit.folder("in_progress").exists()


@pytest.mark.parametrize("stop", [1, 2, 3])
def test_an_edit_made_meanwhile_is_kept(kit, stop):
    kit.item(DONE)
    folder, name = str(kit.folder("in_progress")), "summary.md" if stop != 2 else "spec.md"
    late = halted(kit, stop, f"f = Path({folder!r}); f.joinpath('note.txt').write_text('mine'); p = f / {name!r}; "
                             "p.write_text(p.read_text() + 'A later word.' + chr(10))")
    assert late.returncode == 0, late.stderr
    target = kit.folder("completed")
    assert (target / "note.txt").read_text() == "mine" and not kit.folder("in_progress").exists()
    assert "A later word." in (target / name).read_text()


@pytest.mark.parametrize("stop", [2, 3])
def test_a_check_reopened_meanwhile_brings_the_item_back(kit, stop):
    spec = kit.item(DONE)
    before = bodies(spec.parent)
    late = halted(kit, stop, f"q = Path({str(spec)!r}); q.write_text(q.read_text().replace('- [x] One', '- [ ] One'))")
    assert late.returncode == 1 and "“One” is open" in late.stderr and "work/in_progress/" in late.stderr
    assert not kit.folder("completed").exists() and not list(kit.root.glob(".completing-*"))
    assert bodies(spec.parent) == {**before, "spec.md": before["spec.md"].replace("- [x] One", "- [ ] One")}
    assert all("status: in_progress\n" in text and "completed_at" not in text.split("---\n")[1]
               for text in (spec.with_name(name).read_text() for name in before))
    assert kit.validate().returncode == 0
    spec.write_text(spec.read_text().replace("- [ ] One", "- [x] One"))
    assert kit.run("complete_work_item.py", ITEM, "--date", AFTER).returncode == 0


def test_old_records_warn_and_later_ones_fail(kit):
    kit.item(OPEN)
    kit.move_by_hand(BEFORE)
    old = kit.validate()
    assert old.returncode == 0 and "1 completed item(s) outside the rule have unresolved acceptance checks" in old.stderr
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


REPEATED = DONE + "\n" + DONE


@pytest.mark.parametrize("checks", [OPEN, REPEATED, "## Goal\nNo checks.\n"])
@pytest.mark.parametrize("day, setting, holds", [(AFTER, "", True), (BEFORE, "", False), (AFTER, "off", False)])
def test_command_validators_and_checkpoint_ask_one_rule(kit, monkeypatch, checks, day, setting, holds):
    monkeypatch.setenv("PENTACLE_COMPLETION_CHECKS", setting)
    env = {"PENTACLE_COMPLETION_CHECKS": setting}
    kit.item(checks)
    done = kit.run("complete_work_item.py", ITEM, "--date", day, **env)
    assert done.returncode == int(holds) and SPEC_ID[5:].split("__")[1] in done.stderr
    if holds:
        kit.move_by_hand(day)
    assert kit.validate(**env).returncode == int(holds)
    assert SPEC_ID in kit.validate("--list-unresolved", **env).stderr
    checkpoint = work_checkpoint(SPEC_ID, root=kit.root)
    codes = [row["code"] for row in checkpoint["deficiencies"] if row["field"] == "acceptance"]
    assert codes == ["acceptance_unresolved"] * holds and ("warnings" in checkpoint) is not holds


@pytest.mark.parametrize("setting", ["", "off"])
def test_a_repeated_section_in_an_open_item_follows_the_same_rule(kit, monkeypatch, setting):
    monkeypatch.setenv("PENTACLE_COMPLETION_CHECKS", setting)
    kit.item(REPEATED)
    checkpoint = work_checkpoint(SPEC_ID, root=kit.root)
    assert ("acceptance" in [row["field"] for row in checkpoint["deficiencies"]]) is not (setting == "off")
    assert ("warnings" in checkpoint) is (setting == "off") and checkpoint["facts"]["acceptance_error"] == "repeated"


@pytest.mark.parametrize("fence", ["- ```md\n  - [ ] Example\n  ```\n", "```\n- [x] Never closed\n"])
def test_a_fence_in_the_checks_does_not_hide_the_retro(kit, fence):
    kit.item(DONE + fence)
    done = kit.run("complete_work_item.py", ITEM, "--date", AFTER)
    assert done.returncode == 0, done.stderr
    assert kit.validate().returncode == 0


def test_the_stale_warning_reads_the_same_checks(kit):
    kit.item("## Acceptance Criteria\n```\n- [ ] Example\n```\n- [ ] One (waived: no phone part)\n")
    assert "no acceptance check resolved" not in kit.validate().stderr
    kit.folder("in_progress").joinpath("spec.md").write_text(
        kit.folder("in_progress").joinpath("spec.md").read_text().replace("(waived: no phone part)", ""))
    assert "no acceptance check resolved (1)" in kit.validate().stderr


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
