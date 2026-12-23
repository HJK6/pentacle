"""Validate new dashboard link publications at the chat producer boundary."""
import re

from _shared.asset_schema import CATALOG_BOARD_ID_RE, NEXT_WEB_HOST_ACTIONS
from sessions import VerbError

_DESIGN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
_REVISION_ID = re.compile(r"[0-9a-f]{64}")
_SEGMENT = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
_MAX_SEGMENTS = 3
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def validate_design_link(value):
    if (not isinstance(value, dict)
            or set(value) != {"dashboard", "target", "title", "subtitle", "revision_id"}
            or value["dashboard"] != "design"):
        raise VerbError("dashboard_link_invalid", "A Design link needs a target and recorded preview")
    target = value["target"]
    if (not isinstance(target, dict)
            or set(target) not in ({"project_id", "design_id"}, {"project_id", "design_id", "view_id"})
            or any(not isinstance(part, str) or not _DESIGN_ID.fullmatch(part) for part in target.values())):
        raise VerbError("dashboard_link_invalid", "Invalid Design project, board or screen ID")
    revision = value["revision_id"]
    if (not isinstance(revision, str) or not _REVISION_ID.fullmatch(revision)
            or any(not isinstance(value[key], str) or not value[key].strip() for key in ("title", "subtitle"))):
        raise VerbError("dashboard_link_invalid", "A Design link needs titles and a recorded revision")
    return {**value, "target": dict(target), "title": value["title"].strip(), "subtitle": value["subtitle"].strip()}


def require_design_png(attachments):
    if len(attachments) != 1 or attachments[0].get("mime") != "image/png":
        raise VerbError("dashboard_link_png_required", "A Design link requires one recorded PNG")


def is_design(link):
    return link["dashboard"] == "design"


def linkable_board(board):
    """A visible hosted view, or a visible web adapter whose host actions Web runs (docs/chat_protocol.md)."""
    if not isinstance(board, dict) or board.get("visible") is False:
        return False
    if board.get("kind") == "hosted-view":
        return True
    return board.get("kind") == "web-adapter" and set(board.get("actions") or ()) <= NEXT_WEB_HOST_ACTIONS


def validate_catalog_link(value, boards):
    """A link to a catalog board, checked against the daemon's live catalog boards (None: no catalog)."""
    def refuse(message):
        raise VerbError("dashboard_link_invalid", message)

    if (not isinstance(value, dict) or not set(value) <= {"dashboard", "target", "title", "subtitle"}
            or not isinstance(value.get("dashboard"), str) or not CATALOG_BOARD_ID_RE.fullmatch(value["dashboard"])):
        refuse("A dashboard link needs a catalog board id and no other field than target, title and subtitle")
    if boards is None:
        refuse("No dashboard catalog is configured: only Design links can be sent")
    board = next((item for item in boards if isinstance(item, dict) and item.get("id") == value["dashboard"]), None)
    if not linkable_board(board):
        refuse("This dashboard cannot be linked: it is not a visible catalog board Web can open")
    link = {"dashboard": value["dashboard"]}
    if "target" in value:
        target = value["target"]
        path = target.get("path") if isinstance(target, dict) and set(target) == {"path"} else None
        if (not isinstance(path, list) or not 1 <= len(path) <= _MAX_SEGMENTS
                or any(not isinstance(part, str) or not _SEGMENT.fullmatch(part) for part in path)):
            refuse("A dashboard target is a path of one to three lowercase segments")
        if board["kind"] == "hosted-view":
            refuse("A hosted dashboard takes no target")
        link["target"] = {"path": list(path)}
    for key in ("title", "subtitle"):
        if key in value:
            if not isinstance(value[key], str) or not value[key].strip():
                refuse("A dashboard link title or subtitle must be non-empty text")
            link[key] = value[key].strip()
    return link


async def validate_dashboard_link(value, read_boards):
    """The one check every publication path runs. Design keeps its own rules and error codes."""
    if not isinstance(value, dict) or value.get("dashboard") == "design":
        return validate_design_link(value)
    return validate_catalog_link(value, await read_boards() if read_boards is not None else None)


def require_catalog_link_shape(value, text, upload_count):
    """A link to anything but Design needs text and at most one upload.

    Each path runs this before its ordinary field and upload count checks, so every path refuses such a
    link as ``dashboard_link_invalid``. It reads no catalog. Design keeps its own checks and their order.
    """
    if isinstance(value, dict) and value.get("dashboard") == "design":
        return
    if not text.strip():
        raise VerbError("dashboard_link_invalid", "A dashboard link needs message text")
    if upload_count > 1:
        raise VerbError("dashboard_link_invalid", "A dashboard link carries no picture or one PNG")


def require_link_content(link, text, attachments):
    """Design needs its one PNG. Any other link has text, and no picture or exactly one PNG."""
    if is_design(link):
        require_design_png(attachments)
        return
    require_catalog_link_shape(link, text, len(attachments))
    if attachments and attachments[0].get("mime") != "image/png":
        raise VerbError("dashboard_link_invalid", "A dashboard link carries no picture or one PNG")


def require_link_png_bytes(link, data):
    if not data.startswith(PNG_SIGNATURE):
        if is_design(link):
            raise VerbError("dashboard_link_png_required", "A Design link requires one recorded PNG")
        raise VerbError("dashboard_link_invalid", "A dashboard link picture must be a PNG")
