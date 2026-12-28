"""`agent-orch prompt ask` card flags: build the `card` object, upload its pictures and
resolve a review card's screens from the Design library.

The card contract and its checks live in `_shared.question_card`; this module only
gathers a card from flags and a file, turns picture paths into uploaded blobs, and
reads a board from the Design library on this host.
"""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, Callable

import _shared
from _shared.question_card import (
    CardFormatError,
    DESIGN_ID,
    KINDS,
    REPORT_OPTIONS,
    REPORT_TITLE_MAX,
    SCREENS_MAX,
    SECRET_DECLINE_LABEL,
    SECRET_DECLINE_VALUE,
    plan_revision,
    validate_question_card,
)

from .prompt_protocol import PromptOption, PromptValidationError

CARD_FILE_MAX_BYTES = 256 * 1024
IMAGE_MAX_BYTES = 25 * 1024 * 1024
FLAG_KEYS = ("kind", "subkind", "recommended", "deadline")
DESIGN_FLAGS = ("design_project", "design_board", "design_label", "design_view")
REPORT_FLAGS = ("report_asset", "report_session")
SECRET_FLAGS = ("secret_name", "secret_used_by", "secret_field")
REPORT_LABELS = ("Accept", "Reject", "Submit feedback")
_PLACEHOLDER = {"sha": "0" * 64, "mime": "image/png", "bytes": 1}
_MAGIC = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"))
# Library refusals worth showing as they are; anything else is a local problem.
_LIBRARY_REASONS = {
    "No verified current revision for this Design project on this host",
    "Design board was not found", "Design board has no screen",
    "Design screen was not found on this board", "Design screen has no recorded PNG",
    "Recorded PNG exceeds the attachment limit",
}

Upload = Callable[[bytes], str]
# Reads the report row (asset_id, the publisher's host:session or None for the asker's own row).
ReadReport = Callable[[str, "str | None"], dict]


def add_arguments(parser) -> None:
    parser.add_argument(
        "--kind", choices=KINDS,
        help="Card kind: approval, decision, action, input, check or review. A card changes how a "
             "question is drawn, not whether it may be asked. --body must still say the whole ask "
             "in plain words: voice and clients without cards show only the body.")
    parser.add_argument("--subkind", help="approval: spend, send, limit, permission or routine; action: code; "
                                           "input: secret; review: report.")
    parser.add_argument("--recommended", metavar="VALUE",
                        help="Option value to mark and preselect (single_choice only).")
    parser.add_argument("--deadline", help="One line, up to 60 characters, shown on the card.")
    parser.add_argument(
        "--card-file", metavar="PATH",
        help="JSON card object (blocks, input, ...). A decision can include plan.markdown. "
             "The command derives the revision from the exact UTF-8 text. An image block or option image may give "
             '"path" instead of "blob"; the PNG or JPEG is uploaded and the blob written. '
             "Combine with the flags above; a key given both ways is an error.")
    parser.add_argument("--design-project", help="With --kind review: the Design library project.")
    parser.add_argument("--design-board", help="With --kind review: the board to review.")
    parser.add_argument("--design-label", help="With --kind review: revision label, e.g. 'revision 3' (up to 24).")
    parser.add_argument(
        "--design-view", action="append", dest="design_view", metavar="VIEW",
        help="With --kind review: a screen to show (repeat, in order). Without it, every screen on "
             "the board that is not a prototype, up to 12.")
    parser.add_argument(
        "--secret-name", metavar="NAME",
        help="With --kind input --subkind secret: where the value is kept, lower-case words joined by - and up "
             "to four parts joined by / (cloudflare/api-token). Use it with `agent-orch secret run`.")
    parser.add_argument("--secret-used-by", metavar="TEXT",
                        help="With --subkind secret: one line, up to 60 characters, saying what will use it.")
    parser.add_argument(
        "--secret-field", action="append", metavar="ID:LABEL[:secret]",
        help="With --subkind secret: a field to ask for (repeat for a second). A last part `secret` hides what "
             "is typed; at least one field must be secret. The card has no text box and the value never "
             "reaches you: ask with this card, never in a chat or an ordinary question.")
    parser.add_argument(
        "--report-asset", metavar="ASSET_ID",
        help="With --kind review --subkind report: the report to review, read from this host's daemon. "
             "Fills the card's report and its fixed options Accept, Reject and Submit feedback (no --option).")
    parser.add_argument(
        "--report-session", metavar="HOST:SESSION",
        help="With --report-asset: the publisher's session when it is not yours, as --session does for "
             "agent-orch asset comments.")


def wants_card(args) -> bool:
    return bool(getattr(args, "card_file", None)
                or any(getattr(args, key, None) is not None
                       for key in FLAG_KEYS + DESIGN_FLAGS + REPORT_FLAGS + SECRET_FLAGS))


def no_own_answer_warning(card: "dict | None") -> str | None:
    """Explain special answer controls to an asker who gave --allow-custom."""
    card = card or {}
    if card.get("kind") == "review":
        which = "a review card"
    elif (card.get("input") or {}).get("type") == "code":
        return "use the code field for a code and the separate answer field for a reply without a code"
    elif card.get("subkind") == "secret":
        which = "a secret card"
    elif card.get("subkind") == "routine":
        # Temporary: once every phone has the build that draws the field, delete this branch and its test.
        return "older phones show no own-answer field on a routine card; drop --subkind routine if words may be needed"
    else:
        return None
    return f"--allow-custom has no effect: {which} has no own-answer field"


def parse_secret_field(raw: str) -> dict[str, Any]:
    """`id:label[:secret]` as a card field; a label may hold colons, and a last part `secret` marks the field."""
    parts = raw.split(":")
    if len(parts) < 2:
        raise _error(f"--secret-field {raw!r}: wants id:label[:secret]")
    secret = len(parts) >= 3 and parts[-1] == "secret"
    return {"id": parts[0], "label": ":".join(parts[1:-1] if secret else parts[1:]), "secret": secret}


def _fill_secret(card: dict, args, options: list[PromptOption]) -> list[PromptOption]:
    """Fill a secret card's `secret` object from the flags and give it its one fixed option, the decline."""
    if card.get("kind") != "input" or card.get("subkind") != "secret":
        raise _error("--secret-name, --secret-used-by and --secret-field are for --kind input --subkind secret; "
                     "a secret card needs --kind input and --subkind secret")
    if options:
        raise _error("a secret card's one option is fixed (\u201cI don\u2019t have it\u201d); give no --option")
    given = [key for key in SECRET_FLAGS if getattr(args, key, None)]
    if given:
        if "secret" in card:
            raise _error("secret is given both by the --secret-* flags and in --card-file")
        missing = [f"--{key.replace('_', '-')}" for key in SECRET_FLAGS if not getattr(args, key, None)]
        if missing:
            raise _error(f"a secret card needs {', '.join(missing)}")
        card["secret"] = {"name": args.secret_name, "used_by": args.secret_used_by,
                          "fields": [parse_secret_field(raw) for raw in args.secret_field]}
    return [PromptOption(label=SECRET_DECLINE_LABEL, value=SECRET_DECLINE_VALUE)]


def report_options() -> list[PromptOption]:
    """A report review's three options, in the contract's order."""
    return [PromptOption(label=label, value=value) for label, value in zip(REPORT_LABELS, REPORT_OPTIONS)]


def _report_title(title: str) -> str:
    """The report's title cut to the card's limit in code points, the last an ellipsis when cut."""
    title = title.strip()
    return title if len(title) <= REPORT_TITLE_MAX else title[:REPORT_TITLE_MAX - 1].rstrip() + "\u2026"


def _fill_report(card: dict, args, options: list[PromptOption],
                 read_report: "ReadReport | None") -> list[PromptOption]:
    """Fill a report review's card.report from the row and give it its fixed options."""
    asset_id = getattr(args, "report_asset", None)
    session = getattr(args, "report_session", None)
    if card.get("kind") != "review" or card.get("subkind") != "report":
        raise _error("--report-asset and --report-session are for --kind review --subkind report")
    if "report" in card:
        raise _error("report is filled from --report-asset; leave it out of --card-file")
    if not asset_id:
        raise _error("a report review needs --report-asset")
    if options:
        raise _error("a report review's options are fixed (Accept, Reject, Submit feedback); give no --option")
    if read_report is None:
        raise _error("a report review needs this host's daemon to read the report")
    row = read_report(asset_id, session)
    revision = row.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise _error("the daemon on this host did not return the report's revision; it needs the report-card release")
    stream_id = row.get("stream_id") or session
    card["report"] = {"asset_id": row.get("asset_id") or asset_id, "stream_id": stream_id,
                      "revision": revision, "title": _report_title(str(row.get("title") or ""))}
    return report_options()


def _error(message: str) -> PromptValidationError:
    return PromptValidationError(message)


def _read_card_file(path: str) -> dict[str, Any]:
    try:
        raw = Path(path).expanduser().read_bytes()
    except OSError as exc:
        raise _error(f"--card-file: cannot read {path}: {exc.strerror or exc}") from exc
    if len(raw) > CARD_FILE_MAX_BYTES:
        raise _error(f"--card-file: too large (limit={CARD_FILE_MAX_BYTES}, actual={len(raw)})")
    try:
        card = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _error(f"--card-file: not valid JSON: {exc}") from exc
    if not isinstance(card, dict):
        raise _error("--card-file: must hold one JSON object")
    plan = card.get("plan")
    if isinstance(plan, dict) and "markdown" in plan and "revision" not in plan:
        try:
            plan["revision"] = plan_revision(plan["markdown"])
        except CardFormatError as exc:
            raise _error(str(exc)) from exc
    return card


def has_plan(args) -> bool:
    """Whether this ask carries a plan, also when it failed before its envelope was built."""
    if not getattr(args, "card_file", None):
        return False
    try:
        return "plan" in _read_card_file(args.card_file)
    except PromptValidationError:
        return True


def _picture_holders(card: dict, options: list[PromptOption]) -> list[dict]:
    """Every dict that may carry a picture by `path`: image blocks and option images."""
    holders = [block for block in (card.get("blocks") or []) if isinstance(block, dict) and block.get("type") == "image"]
    holders += [option.extras["image"] for option in options
                if option.extras and isinstance(option.extras.get("image"), dict)]
    return holders


def _png_or_jpeg(data: bytes, label: str) -> str:
    for signature, mime in _MAGIC:
        if data.startswith(signature):
            return mime
    raise _error(f"{label}: unsupported image type (only PNG and JPEG are accepted)")


def _read_picture(path: Path, label: str) -> bytes:
    from .file_delivery import bounded_read

    try:
        data = bounded_read(path, IMAGE_MAX_BYTES)
    except FileNotFoundError as exc:
        raise _error(f"{label}: file not found: {path}") from exc
    except (OSError, ValueError, Exception) as exc:  # noqa: BLE001 - AttachmentError and friends
        raise _error(f"{label}: cannot read {path}: {exc}") from exc
    if not data:
        raise _error(f"{label}: file is empty: {path}")
    return data


def _blob_for(data: bytes, upload: Upload, label: str, expected_sha: str | None = None) -> dict[str, Any]:
    mime = _png_or_jpeg(data, label)
    sha = upload(data)
    if expected_sha is not None and sha != expected_sha:
        raise _error(f"{label}: the uploaded blob did not match the recorded picture")
    return {"sha": sha, "mime": mime, "bytes": len(data)}


def _library_run(*argv: str) -> dict[str, Any]:
    # The release .pth points _shared at app/services, as in a source checkout.
    script = Path(_shared.__file__).resolve().parents[2] / "scripts/design-library.cjs"
    try:
        result = subprocess.run(["node", str(script), *argv], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _error("Cannot read the Design library on this host") from exc
    if result.returncode:
        reason = result.stderr.strip()
        raise _error(reason if reason in _LIBRARY_REASONS else "Cannot read the Design library on this host")
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise _error("Cannot read the Design library on this host") from exc


def resolve_review(args, upload: Upload) -> dict[str, Any]:
    """`card.design` for a board: every screen from one read of the verified current revision."""
    project, board, label = args.design_project, args.design_board, args.design_label
    views = list(getattr(args, "design_view", None) or [])
    missing = [flag for flag, value in (("--design-project", project), ("--design-board", board),
                                         ("--design-label", label)) if not value]
    if missing:
        raise _error(f"--kind review needs {', '.join(missing)}")
    for value in (project, board, *views):
        if not DESIGN_ID.fullmatch(value):
            raise _error(f"invalid Design project, board or screen ID: {value!r}")
    if len(set(views)) != len(views):
        raise _error("--design-view names a screen twice")
    if len(views) > SCREENS_MAX:
        raise _error(f"a review shows up to {SCREENS_MAX} screens; --design-view names {len(views)}")
    flags = ["--project", project, "--design", board] + (["--views", ",".join(views)] if views else [])
    first = _library_run("board-screens", *flags)
    if not views and first["total"] > SCREENS_MAX:
        raise _error(
            f"board {board} has {first['total']} screens and a review shows up to {SCREENS_MAX}; "
            "name the ones to show with --design-view")
    screens = []
    for screen in first["screens"]:
        where = f"screen {screen['view_id']}"
        data = _read_picture(Path(screen["path"]), where)
        if _png_or_jpeg(data, where) != "image/png":
            raise _error(f"{where}: recorded picture is not a PNG")
        if hashlib.sha256(data).hexdigest() != screen["sha256"]:
            raise _error(f"{where}: recorded PNG failed verification")
        screens.append({"view_id": screen["view_id"], "title": screen["title"],
                        "blob": _blob_for(data, upload, where, screen["sha256"]),
                        "w": screen["w"], "h": screen["h"]})
    again = _library_run("board-screens", *flags)
    if (again["revision_id"] != first["revision_id"]
            or [s["sha256"] for s in again["screens"]] != [s["sha256"] for s in first["screens"]]):
        raise _error("the selected Design revision changed while its screens were being read; "
                     "nothing was asked. Run the command again")
    return {"project_id": project, "design_id": board, "revision_id": first["revision_id"],
            "label": label, "screens": screens}


def build_card(args, options: list[PromptOption], *, response_mode: str,
               upload: Upload, read_report: "ReadReport | None" = None) -> tuple[dict | None, list[PromptOption]]:
    """The card for this ask (or None) and the options with their pictures uploaded."""
    if not wants_card(args):
        return None, options
    card = _read_card_file(args.card_file) if getattr(args, "card_file", None) else {}
    for key in FLAG_KEYS:
        value = getattr(args, key, None)
        if value is None:
            continue
        if key in card:
            raise _error(f"{key} is given both by --{key} and in --card-file")
        card[key] = value
    if "kind" not in card:
        raise _error("a card needs a kind: give --kind or put kind in --card-file")
    design_flags = [key for key in DESIGN_FLAGS if getattr(args, key, None) is not None]
    if design_flags and card["kind"] != "review":
        raise _error("--design-project, --design-board, --design-label and --design-view are for --kind review")
    card.setdefault("v", 1)
    report_flags = [key for key in REPORT_FLAGS if getattr(args, key, None) is not None]
    if report_flags or (card.get("subkind") == "report" and "report" not in card):
        # Read before the draft check, so the card is checked with its report and options.
        options = _fill_report(card, args, options, read_report)
    if card.get("subkind") == "secret" or any(getattr(args, key, None) for key in SECRET_FLAGS):
        options = _fill_secret(card, args, options)
    holders = _picture_holders(card, options)
    pending = [h for h in holders if "path" in h]
    for holder in pending:
        if "blob" in holder:
            raise _error("a picture gives path or blob, not both")
    # Check the card as written first, so a violation is reported before any upload.
    draft, draft_options = copy.deepcopy(card), copy.deepcopy(options)
    for holder in _picture_holders(draft, draft_options):
        if "path" in holder:
            holder.pop("path")
            holder["blob"] = dict(_PLACEHOLDER)
    if design_flags and "design" not in draft:
        # Stands in for the board's screens, so the rest of the card is checked before any upload.
        draft["design"] = {"project_id": args.design_project or "p", "design_id": args.design_board or "b",
                           "revision_id": "0" * 64, "label": args.design_label or "revision 1",
                           "screens": [{"view_id": "v", "title": "v", "blob": dict(_PLACEHOLDER), "w": 1, "h": 1}]}
    _check(draft, response_mode, draft_options)
    uploaded: dict[Path, dict[str, Any]] = {}
    for holder in pending:
        path = Path(holder["path"]).expanduser() if isinstance(holder["path"], str) else None
        if path is None:
            raise _error("a picture path must be a string")
        if path not in uploaded:
            uploaded[path] = _blob_for(_read_picture(path, str(path)), upload, str(path))
        holder.pop("path")
        holder["blob"] = dict(uploaded[path])
    if design_flags:
        if "design" in card:
            raise _error("design is given both by the --design-* flags and in --card-file")
        card["design"] = resolve_review(args, upload)
    _check(card, response_mode, [option.as_dict() for option in options])
    return card, options


def _check(card: dict, response_mode: str, options: list) -> None:
    flat = [option.as_dict() if isinstance(option, PromptOption) else option for option in options]
    try:
        validate_question_card(card, response_mode=response_mode, options=flat)
    except CardFormatError as exc:
        raise _error(str(exc)) from exc
