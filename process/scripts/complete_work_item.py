#!/usr/bin/env python3
"""Complete a work item: check it, then move spec.md and summary.md to work/completed/.

Usage:
    python3 scripts/complete_work_item.py <repo>__<topic> [--date YYYY-MM-DD]

The item completes when every acceptance check is ticked or ends with
(waived: why it does not apply) and spec.md has a Retro section. Otherwise the
command names what is left and changes nothing. It sets status, source_path,
updated_at and completed_at in both files and keeps everything else.

The finished folder is prepared aside and takes the place of the open one in
one step. A run that was cut off at that moment is put back by the next run.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import memory_config  # noqa: E402
from acceptance import explain, rule_start, unresolved  # noqa: E402
from memory_frontmatter import load_frontmatter_and_body  # noqa: E402
from new_work_item import load_statuses, render_frontmatter, validate_files  # noqa: E402
from validate_memory_v2 import _has_retro_header  # noqa: E402

NAMES = ("spec.md", "summary.md")


def find_open(root: Path, item: str) -> Path:
    statuses, terminal = load_statuses(root)
    for name in statuses:
        folder = root / "work" / name / item
        if folder.is_dir():
            if name in terminal:
                raise SystemExit(f"{item} is already in work/{name}/.")
            missing = [name for name in NAMES if not (folder / name).is_file()]
            if missing:
                raise SystemExit(f"{folder.relative_to(root)} has no {' and no '.join(missing)}.")
            return folder
    raise SystemExit(f"No open work item {item!r}. Give its folder name, for example example-app__example_change.")


def refusals(item: str, spec: str) -> list[str]:
    found = []
    findings = unresolved(spec) if rule_start() else []
    if findings:
        found.append(explain(item, findings))
    if not _has_retro_header(spec):
        found.append(f"{item}: spec.md has no Retro section. Add `## Retro` with what you learned, "
                     "or `## Retro — none: <reason>`.")
    return found


def recover(root: Path, item: str, target: Path) -> None:
    """Clear what a cut-off run left. The open folder is set aside under the status it had."""
    for kept in root.glob(f".completing-{item}@*"):
        origin = root / "work" / kept.name.rpartition("@")[2] / item
        if target.exists():
            shutil.rmtree(kept)  # The finished folder is in place; this is the former open one.
        elif origin.exists():
            raise SystemExit(f"{kept.name} holds an earlier copy of {item}. Compare it with "
                             f"{origin.relative_to(root)} and remove one of them.")
        else:
            kept.rename(origin)
    shutil.rmtree(root / f".completing-{item}", ignore_errors=True)


def complete(root: Path, item: str, today: str) -> Path:
    target = root / "work" / "completed" / item
    recover(root, item, target)
    source = find_open(root, item)
    if target.exists():
        raise SystemExit(f"{target.relative_to(root)} already exists.")
    before = {name: (source / name).read_bytes() for name in NAMES}
    found = refusals(item, before["spec.md"].decode("utf-8"))
    if found:
        raise SystemExit("Nothing was changed.\n" + "\n".join(f"- {line}" for line in found))
    staged, kept = root / f".completing-{item}", root / f".completing-{item}@{source.parent.name}"
    # Prepared under its final path, so the workspace's own file check reads it as it will be.
    final = staged / "work" / "completed" / item
    try:
        shutil.copytree(source, final, symlinks=True)
        shutil.copytree(root / "schema", staged / "schema")
        for name in NAMES:
            metadata, body = load_frontmatter_and_body(final / name)
            metadata.update(status="completed", source_path=f"work/completed/{item}/{name}",
                            updated_at=today, completed_at=today)
            (final / name).write_text(render_frontmatter(metadata) + body, encoding="utf-8")
        problems = validate_files([final / name for name in NAMES], staged)
        if problems:
            raise SystemExit("Nothing was changed.\n" + "\n".join(f"- {line}" for line in problems))
        if {name: (source / name).read_bytes() for name in NAMES} != before:
            raise SystemExit("Nothing was changed. The item was edited meanwhile, run the command again.")
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(kept)
        final.rename(target)
    finally:
        recover(root, item, target)
    return target


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("item", help="folder name of the item, e.g. example-app__example_change")
    parser.add_argument("--date", default=None, help="YYYY-MM-DD completion date (default: today)")
    parser.add_argument("--root", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = Path(args.root).resolve() if args.root else memory_config.ROOT
    try:
        today = _dt.date.fromisoformat(args.date).isoformat() if args.date else _dt.date.today().isoformat()
    except ValueError:
        raise SystemExit(f"{args.date!r} is not a date like 2026-01-31.")
    if Path(args.item).name != args.item or args.item.startswith("."):
        raise SystemExit("Give the folder name of the item, not a path.")
    print(complete(root, args.item, today).relative_to(root).as_posix())
    print("next: bring the Status line in summary.md up to date, then run "
          "scripts/generate_catalog.py and scripts/validate_memory_v2.py.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
