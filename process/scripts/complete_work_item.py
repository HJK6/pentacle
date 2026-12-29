#!/usr/bin/env python3
"""Complete a work item: check it, then move spec.md and summary.md to work/completed/.

Usage:
    python3 scripts/complete_work_item.py <repo>__<topic> [--date YYYY-MM-DD]

The item completes when every acceptance check is ticked or ends with
(waived: <reason>) and spec.md has a Retro section. Otherwise the
command names what is left and changes nothing. Where the rule for checks does
not hold (see acceptance.py) open checks are only named. It sets status,
source_path, updated_at and completed_at in both files and keeps everything else.

Both files are changed where they are, each in one step. Then the folder is
renamed, so the item is always in exactly one place. If a check was reopened
meanwhile, the item goes back to its open folder. A run that was cut off in
between is finished by running the command again; until then the validator says
that the status and the folder differ.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import memory_config  # noqa: E402
from acceptance import explain, judge  # noqa: E402
from memory_frontmatter import load_frontmatter_and_body, load_schema, validate_frontmatter  # noqa: E402
from new_work_item import load_statuses, render_frontmatter  # noqa: E402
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


def refusals(item: str, spec: str, today: str) -> tuple[list[str], list[str]]:
    errors, warnings = ([explain(item, found)] if found else [] for found in judge(spec, today))
    if not _has_retro_header(spec):
        errors.append(f"{item}: spec.md has no Retro section. Add `## Retro` with what you learned, "
                      "or `## Retro — none: <reason>`.")
    return errors, warnings


def with_status(path: Path, status: str, today: str) -> tuple[dict, str]:
    """This file as it will be: only the frontmatter changes, the text stays."""
    metadata, body = load_frontmatter_and_body(path)
    metadata.update(status=status, source_path=f"work/{status}/{path.parent.name}/{path.name}",
                    updated_at=today, completed_at=today)
    if status != "completed":
        del metadata["completed_at"]
    return metadata, render_frontmatter(metadata) + body


def aside(root: Path, item: str, name: str) -> Path:
    return root / f".completing-{item}-{name}"


def put_status(root: Path, path: Path, status: str, today: str) -> None:
    """Write the changed file aside, then swap it in. An edit made meanwhile starts this over."""
    copy = aside(root, path.parent.name, path.name)
    try:
        while True:
            before = path.read_bytes()
            copy.write_text(with_status(path, status, today)[1], encoding="utf-8")
            copy.chmod(path.stat().st_mode & 0o777)
            if path.read_bytes() == before:
                break
        os.replace(copy, path)
    finally:
        copy.unlink(missing_ok=True)


def complete(root: Path, item: str, today: str) -> Path:
    target = root / "work" / "completed" / item
    for name in NAMES:  # Left by a run that was cut off.
        aside(root, item, name).unlink(missing_ok=True)
    source = find_open(root, item)
    if target.exists():
        raise SystemExit(f"{target.relative_to(root)} already exists.")
    found, _ = refusals(item, (source / "spec.md").read_text(encoding="utf-8"), today)
    schema = load_schema(root / "schema" / "document.schema.json")
    for name in NAMES:
        found += [f"{name}: {problem}" for problem in validate_frontmatter(with_status(source / name, "completed", today)[0], schema)]
    if found:
        raise SystemExit("Nothing was changed.\n" + "\n".join(f"- {line}" for line in found))
    for name in NAMES:
        put_status(root, source / name, "completed", today)
    target.parent.mkdir(parents=True, exist_ok=True)
    source.rename(target)
    found, warnings = refusals(item, (target / "spec.md").read_text(encoding="utf-8"), today)
    if found:
        target.rename(source)
        for name in NAMES:
            put_status(root, source / name, source.parent.name, today)
        raise SystemExit(f"It was edited meanwhile and is back in {source.relative_to(root)}/.\n"
                         + "\n".join(f"- {line}" for line in found))
    for line in warnings:
        print("warning:", line, file=sys.stderr)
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
