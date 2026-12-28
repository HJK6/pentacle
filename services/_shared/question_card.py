"""Typed question cards: the one validator behind the command and the daemon.

An envelope may carry a ``card`` object that says what kind of ask a question is and
shows that kind's details in a fixed place. Answers do not change. This module checks
the card and the new option keys (``group``/``chip``, ``entry``, ``image``) and raises
``CardFormatError`` carrying the field, rule, message, limit and actual so the author
can fix the exact violation. Text limits count Unicode code points except for
the plan, whose limit and revision use its original UTF-8 bytes.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Iterable

CARD_VERSION = 1
KINDS = ("approval", "decision", "action", "input", "check", "review")
SUBKINDS = {
    "approval": ("spend", "send", "limit", "permission", "routine"),
    "action": ("code",),
    "input": ("secret", "secret_view"),
    "review": ("report",),
}
DEADLINE_MAX = 60
PLAN_MAX_BYTES = 65_536
BLOCKS_MAX = 6
BLOCKS_AFTER_MAX = 2
GROUP_MAX = 40
CHIP_MAX = 28
ENTRY_UNIT_MAX = 4
OPTION_IMAGE_ALT_MAX = 80
INPUT_TYPES = ("number", "text", "code")
INPUT_UNITS_MAX = 3
INPUT_UNIT_MAX = 6
INPUT_PLACEHOLDER_MAX = 40
SCREENS_MAX = 12
SCREEN_TITLE_MAX = 60
DESIGN_LABEL_MAX = 24
REPORT_TITLE_MAX = 80
REPORT_ASSET_ID_MAX = 512
REPORT_OPTIONS = ("accept", "reject", "feedback")
URL_MAX = 500
SECRET_NAME_PARTS_MAX = 4
SECRET_USED_BY_MAX = 60
SECRET_FIELDS_MAX = 2
SECRET_LABEL_MAX = 40
SECRET_PLACEHOLDER_MAX = 40
SECRET_DECLINE_VALUE = "none"
SECRET_DECLINE_LABEL = "I don\u2019t have it"
#: The shared text a client sends for Skip (pentacle-chat-core `QUESTION_SKIP_TEXT`).
QUESTION_SKIP_TEXT = "Skipped by operator"
OPTION_BASE_KEYS = ("label", "value", "description")
OPTION_EXTRA_KEYS = ("group", "chip", "entry", "image")
MIMES = ("image/png", "image/jpeg")

DESIGN_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
SECRET_NAME_PART = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
SECRET_FIELD_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
# Names every plain object already has. A field id among them could read a client's store for the field
# as already holding something; of these only `constructor` matches SECRET_FIELD_ID, the rest are listed
# so the rule reads the same as the clients' copy.
SECRET_FIELD_ID_RESERVED = frozenset({
    "constructor", "__proto__", "__defineGetter__", "__defineSetter__", "__lookupGetter__", "__lookupSetter__",
    "hasOwnProperty", "isPrototypeOf", "propertyIsEnumerable", "toLocaleString", "toString", "valueOf"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_STREAM_ID_RE = re.compile(r"^[^\s:]+:[^\s:]+$")


class CardFormatError(ValueError):
    """A card or option-extra violation: where, which rule, and the limit when numeric."""

    def __init__(self, *, field: str, rule: str, message: str,
                 limit: object = None, actual: object = None) -> None:
        self.field = field
        self.rule = rule
        self.message = message
        self.limit = limit
        self.actual = actual
        detail = f"{field}: {message} (rule={rule}"
        if limit is not None:
            detail += f", limit={limit}, actual={actual}"
        super().__init__(detail + ")")


def is_secret_card(card: Any) -> bool:
    """Whether ``card`` is an input card of subkind secret (the one kind that is never a text box)."""
    return isinstance(card, dict) and card.get("kind") == "input" and card.get("subkind") == "secret"


def _fail(field: str, rule: str, message: str, limit: object = None, actual: object = None):
    raise CardFormatError(field=field, rule=rule, message=message, limit=limit, actual=actual)


def _object(value: Any, field: str, *, required: Iterable[str], optional: Iterable[str] = ()) -> dict:
    if not isinstance(value, dict):
        _fail(field, "card_type", "must be an object")
    allowed = {*required, *optional}
    for key in value:
        if key not in allowed:
            _fail(f"{field}.{key}", "card_unknown_key", "is not a key this contract defines")
    for key in required:
        if key not in value:
            _fail(f"{field}.{key}", "card_missing_key", "is required")
    return value


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str):
        _fail(field, "card_text_type", "must be a string")
    if "\n" in value or "\r" in value:
        _fail(field, "card_text_one_line", "must be a single line")
    if value != value.strip():
        _fail(field, "card_text_trim", "must not start or end with whitespace")
    if not value:
        _fail(field, "card_text_empty", "must not be empty")
    if len(value) > limit:
        _fail(field, "card_text_cap", "is too long", limit, len(value))
    return value


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        _fail(field, "card_number", "must be a finite number")
    return value


def _percent(value: Any, field: str) -> float:
    number = _number(value, field)
    if not 0 <= number <= 100:
        _fail(field, "card_number_range", "must be between 0 and 100", 100, number)
    return number


def _list(value: Any, field: str, low: int, high: int) -> list:
    if not isinstance(value, list):
        _fail(field, "card_list_type", "must be a list")
    if not low <= len(value) <= high:
        _fail(field, "card_list_count", f"must hold {low} to {high} entries", high, len(value))
    return value


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _blob(value: Any, field: str) -> dict:
    _object(value, field, required=("sha", "mime", "bytes"))
    if not isinstance(value["sha"], str) or not _HEX64_RE.fullmatch(value["sha"]):
        _fail(f"{field}.sha", "card_blob", "must be 64 lowercase hex characters")
    if value["mime"] not in MIMES:
        _fail(f"{field}.mime", "card_blob", "must be image/png or image/jpeg")
    if not _positive_int(value["bytes"]):
        _fail(f"{field}.bytes", "card_blob", "must be a positive integer size")
    return value


def _design_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not DESIGN_ID.fullmatch(value):
        _fail(field, "design_id", "must be a Design id: lowercase letters, digits and dashes")
    return value


def _block(block: Any, field: str, *, text_only: bool = False) -> None:
    if not isinstance(block, dict):
        _fail(field, "card_type", "must be an object")
    if "type" not in block:
        _fail(f"{field}.type", "card_missing_key", "is required")
    kind = block["type"]
    if text_only and kind != "text":
        _fail(f"{field}.type", "card_block_type", "blocks_after holds only text blocks")
    if kind == "amount":
        _object(block, field, required=("type", "value", "caption"))
        _text(block["value"], f"{field}.value", 24)
        _text(block["caption"], f"{field}.caption", 60)
    elif kind == "facts":
        _object(block, field, required=("type", "rows"))
        for i, row in enumerate(_list(block["rows"], f"{field}.rows", 1, 5)):
            _object(row, f"{field}.rows[{i}]", required=("label", "value"))
            _text(row["label"], f"{field}.rows[{i}].label", 24)
            _text(row["value"], f"{field}.rows[{i}].value", 80)
    elif kind == "text":
        _object(block, field, required=("type", "text"), optional=("label",))
        _text(block["text"], f"{field}.text", 300)
        if "label" in block:
            _text(block["label"], f"{field}.label", 24)
    elif kind == "flag":
        _object(block, field, required=("type", "text"))
        _text(block["text"], f"{field}.text", 160)
    elif kind == "meter":
        _object(block, field, required=("type", "value", "cap", "caption"), optional=("proposed",))
        _percent(block["value"], f"{field}.value")
        _percent(block["cap"], f"{field}.cap")
        if "proposed" in block:
            _percent(block["proposed"], f"{field}.proposed")
        _text(block["caption"], f"{field}.caption", 80)
    elif kind == "steps":
        _object(block, field, required=("type", "items"))
        for i, item in enumerate(_list(block["items"], f"{field}.items", 1, 5)):
            _text(item, f"{field}.items[{i}]", 80)
    elif kind == "list":
        _object(block, field, required=("type", "style", "label", "items"))
        if block["style"] not in ("check", "bullet"):
            _fail(f"{field}.style", "card_list_style", "must be check or bullet")
        _text(block["label"], f"{field}.label", 40)
        for i, item in enumerate(_list(block["items"], f"{field}.items", 1, 5)):
            _text(item, f"{field}.items[{i}]", 80)
    elif kind == "link":
        _object(block, field, required=("type", "label", "url"))
        _text(block["label"], f"{field}.label", 40)
        url = _text(block["url"], f"{field}.url", URL_MAX)
        if not url.startswith("https://") or len(url) == len("https://") or re.search(r"\s", url):
            _fail(f"{field}.url", "card_url", "must start with https:// and hold no whitespace")
    elif kind == "image":
        _object(block, field, required=("type", "blob", "alt"), optional=("title", "lines"))
        _blob(block["blob"], f"{field}.blob")
        _text(block["alt"], f"{field}.alt", 80)
        if "title" in block:
            _text(block["title"], f"{field}.title", 40)
        if "lines" in block:
            for i, line in enumerate(_list(block["lines"], f"{field}.lines", 1, 3)):
                _text(line, f"{field}.lines[{i}]", 40)
    elif kind == "preview":
        _object(block, field, required=("type", "title", "body"), optional=("meta", "label"))
        _text(block["title"], f"{field}.title", 60)
        _text(block["body"], f"{field}.body", 160)
        if "meta" in block:
            _text(block["meta"], f"{field}.meta", 24)
        if "label" in block:
            _text(block["label"], f"{field}.label", 40)
    else:
        _fail(f"{field}.type", "card_block_type", "is not a block type this contract defines")


def _input(value: Any) -> None:
    field = "card.input"
    _object(value, field, required=("type",), optional=("units", "placeholder"))
    if value["type"] not in INPUT_TYPES:
        _fail(f"{field}.type", "card_input", "must be number, text or code")
    if "units" in value:
        if value["type"] != "number":
            _fail(f"{field}.units", "card_input", "units are only for a number input")
        for i, unit in enumerate(_list(value["units"], f"{field}.units", 1, INPUT_UNITS_MAX)):
            _text(unit, f"{field}.units[{i}]", INPUT_UNIT_MAX)
    if "placeholder" in value:
        _text(value["placeholder"], f"{field}.placeholder", INPUT_PLACEHOLDER_MAX)


# A secret card's text may not begin or end with one of these, the same explicit set on the phone and in the
# web reader: the union of JavaScript's \s and Python's isspace(), which each language's own trim disagrees on.
SECRET_TEXT_EDGES = frozenset(
    [*map(chr, range(0x09, 0x0E)), *map(chr, range(0x1C, 0x21)), "\u0085", "\u00a0", "\u1680",
     *map(chr, range(0x2000, 0x200B)), "\u2028", "\u2029", "\u202f", "\u205f", "\u3000", "\ufeff"])


def _secret_text(value: Any, field: str, limit: int) -> str:
    """A one-line trimmed string, refused under the secret rule of ``field``."""
    rule = {"used_by": "secret_used_by", "label": "secret_field_label",
            "placeholder": "secret_field_placeholder"}[field.rsplit(".", 1)[-1]]
    try:
        _text(value, field, limit)
    except CardFormatError as exc:
        raise CardFormatError(field=exc.field, rule=rule, message=exc.message,
                              limit=exc.limit, actual=exc.actual) from None
    if value[0] in SECRET_TEXT_EDGES or value[-1] in SECRET_TEXT_EDGES:
        _fail(field, rule, "must not start or end with whitespace")
    return value


def _secret_object(value: Any, field: str, *, required: Iterable[str], optional: Iterable[str] = ()) -> dict:
    try:
        return _object(value, field, required=required, optional=optional)
    except CardFormatError as exc:
        rule = {"card_type": "secret_type", "card_unknown_key": "secret_unknown_key",
                "card_missing_key": "secret_missing_key"}[exc.rule]
        raise CardFormatError(field=exc.field, rule=rule, message=exc.message) from None


def valid_secret_name(name: Any) -> bool:
    """A secret's name: one to four parts joined by /, each matching SECRET_NAME_PART."""
    parts = name.split("/") if isinstance(name, str) else []
    return bool(parts) and len(parts) <= SECRET_NAME_PARTS_MAX and all(
        SECRET_NAME_PART.fullmatch(part) for part in parts)


SAVED_AS = "Saved as "


def is_secret_answer_text(text: Any) -> bool:
    """The only text a secret question may carry: the shared skip, or the daemon's own `Saved as <name>`."""
    return isinstance(text, str) and (
        text == QUESTION_SKIP_TEXT or (text.startswith(SAVED_AS) and valid_secret_name(text[len(SAVED_AS):])))


def _secret(value: Any) -> None:
    field = "card.secret"
    _secret_object(value, field, required=("name", "used_by", "fields"))
    if not valid_secret_name(value["name"]):
        _fail(f"{field}.name", "secret_name",
              "must be lower-case words joined by - and up to four parts joined by /")
    _secret_text(value["used_by"], f"{field}.used_by", SECRET_USED_BY_MAX)
    fields = value["fields"]
    if not isinstance(fields, list) or not 1 <= len(fields) <= SECRET_FIELDS_MAX:
        _fail(f"{field}.fields", "secret_fields", f"must be a list of 1 to {SECRET_FIELDS_MAX} fields",
              SECRET_FIELDS_MAX, len(fields) if isinstance(fields, list) else None)
    seen: set[str] = set()
    for i, item in enumerate(fields):
        at = f"{field}.fields[{i}]"
        _secret_object(item, at, required=("id", "label", "secret"), optional=("placeholder",))
        if not isinstance(item["id"], str) or not SECRET_FIELD_ID.fullmatch(item["id"]):
            _fail(f"{at}.id", "secret_field_id", "must be lower-case letters, digits and dashes, up to 24")
        if item["id"] in SECRET_FIELD_ID_RESERVED:
            _fail(f"{at}.id", "secret_field_id", f"{item['id']!r} is reserved; choose another id")
        if item["id"] in seen:
            _fail(f"{at}.id", "secret_field_duplicate", "names a field already listed")
        seen.add(item["id"])
        _secret_text(item["label"], f"{at}.label", SECRET_LABEL_MAX)
        if not isinstance(item["secret"], bool):
            _fail(f"{at}.secret", "secret_field_secret", "must be true or false")
        if "placeholder" in item:
            _secret_text(item["placeholder"], f"{at}.placeholder", SECRET_PLACEHOLDER_MAX)
    if not any(item["secret"] for item in fields):
        _fail(f"{field}.fields", "secret_field_secret", "at least one field must be secret")


def _secret_view(value: Any) -> None:
    from _shared import secret_view as sv

    if (not isinstance(value, dict) or value.get("store") != "ssm"
            or not sv.valid_parameter_path(value.get("name"))):
        _fail("card.secret_view", "secret_view_source", "requires one full SSM parameter name")
    if set(value) == sv.ASK_KEYS:
        return
    if (set(value) != sv.ASK_KEYS | sv.DAEMON_KEYS
            or any(not isinstance(value[k], str) or not value[k].strip() for k in
                   ("asker_stream_id", "asker_generation", "asker_display_name"))
            or not _STREAM_ID_RE.fullmatch(value["asker_stream_id"])
            or type(value["created_at"]) is not int or type(value["expires_at"]) is not int
            or value["created_at"] <= 0 or value["expires_at"] - value["created_at"] != sv.LIFETIME_MAX_S):
        _fail("card.secret_view", "secret_view_identity", "invalid daemon card metadata")


def _check_secret_view_envelope(card: dict, response_mode: str, options: list) -> None:
    if set(card) != {"v", "kind", "subkind", "secret_view"}:
        _fail("card", "secret_view_shape", "requires only the secret source")
    from _shared import secret_view as sv
    if response_mode != "single_choice" or options != [sv.DECLINE]:
        _fail("options", "secret_view_options", "this card accepts only the fixed decline")


def _design(value: Any) -> None:
    field = "card.design"
    if isinstance(value, dict) and "current" in value:
        _fail(f"{field}.current", "design_current_in_ask",
              "is added by the daemon on delivery; an ask must not carry it")
    _object(value, field, required=("project_id", "design_id", "revision_id", "label", "screens"))
    _design_id(value["project_id"], f"{field}.project_id")
    _design_id(value["design_id"], f"{field}.design_id")
    if not isinstance(value["revision_id"], str) or not _HEX64_RE.fullmatch(value["revision_id"]):
        _fail(f"{field}.revision_id", "design_id", "must be 64 lowercase hex characters")
    _text(value["label"], f"{field}.label", DESIGN_LABEL_MAX)
    seen: set[str] = set()
    for i, screen in enumerate(_list(value["screens"], f"{field}.screens", 1, SCREENS_MAX)):
        at = f"{field}.screens[{i}]"
        _object(screen, at, required=("view_id", "title", "blob", "w", "h"))
        _design_id(screen["view_id"], f"{at}.view_id")
        if screen["view_id"] in seen:
            _fail(f"{at}.view_id", "design_screen_duplicate", "names a screen already listed")
        seen.add(screen["view_id"])
        _text(screen["title"], f"{at}.title", SCREEN_TITLE_MAX)
        _blob(screen["blob"], f"{at}.blob")
        for dimension in ("w", "h"):
            if not _positive_int(screen[dimension]):
                _fail(f"{at}.{dimension}", "design_screen_size", "must be a positive integer")


def _report(value: Any) -> None:
    field = "card.report"
    _object(value, field, required=("asset_id", "stream_id", "revision", "title"))
    _text(value["asset_id"], f"{field}.asset_id", REPORT_ASSET_ID_MAX)
    if not isinstance(value["stream_id"], str) or not _STREAM_ID_RE.fullmatch(value["stream_id"]):
        _fail(f"{field}.stream_id", "report_stream_id", "must be the publisher's host:session")
    if not _positive_int(value["revision"]):
        _fail(f"{field}.revision", "report_revision", "must be a positive integer")
    _text(value["title"], f"{field}.title", REPORT_TITLE_MAX)


def _entry(value: Any, field: str) -> None:
    _object(value, field, required=("type", "unit", "min", "max", "step", "initial"))
    if value["type"] != "number":
        _fail(f"{field}.type", "option_entry", "must be number")
    _text(value["unit"], f"{field}.unit", ENTRY_UNIT_MAX)
    low, high = _number(value["min"], f"{field}.min"), _number(value["max"], f"{field}.max")
    step, initial = _number(value["step"], f"{field}.step"), _number(value["initial"], f"{field}.initial")
    if step <= 0:
        _fail(f"{field}.step", "option_entry", "must be greater than zero")
    if low > high:
        _fail(f"{field}.min", "option_entry", "must not exceed max")
    if not low <= initial <= high:
        _fail(f"{field}.initial", "option_entry", "must lie between min and max")


def option_extras(option: Any, field: str = "option") -> dict:
    """The new option keys of one raw option, checked; refuses any key not in the contract."""
    if not isinstance(option, dict):
        _fail(field, "card_type", "must be an object")
    for key in option:
        if key not in OPTION_BASE_KEYS and key not in OPTION_EXTRA_KEYS:
            _fail(f"{field}.{key}", "option_unknown_key", "is not an option key this contract defines")
    extras = {key: option[key] for key in OPTION_EXTRA_KEYS if key in option}
    used = [name for name, present in (
        ("group", "group" in extras or "chip" in extras), ("entry", "entry" in extras),
        ("image", "image" in extras)) if present]
    if len(used) > 1:
        _fail(field, "option_extra_exclusive",
              f"carries at most one of group/chip, entry and image (found {', '.join(used)})")
    if ("group" in extras) != ("chip" in extras):
        _fail(f"{field}.group", "option_group", "group and chip are always given together")
    if "group" in extras:
        _text(extras["group"], f"{field}.group", GROUP_MAX)
        _text(extras["chip"], f"{field}.chip", CHIP_MAX)
    if "entry" in extras:
        _entry(extras["entry"], f"{field}.entry")
    if "image" in extras:
        image = _object(extras["image"], f"{field}.image", required=("blob", "alt"))
        _blob(image["blob"], f"{field}.image.blob")
        _text(image["alt"], f"{field}.image.alt", OPTION_IMAGE_ALT_MAX)
    return extras


def _check_options(options: list, response_mode: str) -> None:
    extras = [option_extras(option, f"options[{i}]") for i, option in enumerate(options)]
    if sum("entry" in item for item in extras) > 1:
        _fail("options", "option_entry_multiple", "at most one option may carry entry")
    images = sum("image" in item for item in extras)
    if images not in (0, len(options)):
        _fail("options", "option_image_mixed", "either every option has an image or none does")
    runs: list[tuple[str, int]] = []
    for item in extras:
        group = item.get("group")
        if group is None:
            runs.append(("", 0))
        elif runs and runs[-1][0] == group:
            runs[-1] = (group, runs[-1][1] + 1)
        else:
            runs.append((group, 1))
    seen: set[str] = set()
    for group, size in runs:
        if not group:
            continue
        if group in seen:
            _fail("options", "option_group_adjacent", f"options of group {group!r} must be adjacent")
        seen.add(group)
        if not 2 <= size <= 3:
            _fail("options", "option_group_size", f"group {group!r} must hold 2 or 3 adjacent options",
                  3, size)


def _check_secret_envelope(card: dict, response_mode: str, options: list) -> None:
    """A secret question is a single choice of one option, the decline, and never a text box."""
    if "secret" not in card:
        _fail("card.secret", "secret_required", "a secret card says what is being entered")
    if "input" in card:
        _fail("card.input", "secret_input_forbidden", "a secret card has fields, not an input")
    if "recommended" in card:
        _fail("card.recommended", "secret_recommended", "is not allowed on a secret card")
    if response_mode != "single_choice":
        _fail("response_mode", "secret_response_mode", "a secret card uses single_choice")
    if len(options) != 1:
        _fail("options", "secret_options", "a secret card has exactly one option, the decline", 1, len(options))
    option = options[0]
    if (not isinstance(option, dict) or set(option) != {"label", "value"}
            or option["value"] != SECRET_DECLINE_VALUE or option["label"] != SECRET_DECLINE_LABEL):
        _fail("options[0]", "secret_options",
              f"the one option is the decline: label {SECRET_DECLINE_LABEL!r}, value {SECRET_DECLINE_VALUE!r}, "
              "and no other key")


def _check_plan_tables(markdown: str) -> None:
    """Match the reader's pipe splitting, but reject ragged tables at creation."""
    previous_width = table_width = None
    for number, line in enumerate(markdown.split("\n"), 1):
        if "|" not in line:
            previous_width = table_width = None
            continue
        cells = line.strip().removeprefix("|").removesuffix("|").split("|")
        if table_width is None and previous_width is not None and re.fullmatch(r"[\s:|]*-[\s:|-]*", line):
            if not all(re.fullmatch(r":?-+:?", cell.strip()) for cell in cells):
                _fail("card.plan.markdown", "plan_table", f"table divider at line {number} needs dashes in every cell")
            table_width = previous_width
        if table_width is not None and len(cells) != table_width:
            _fail("card.plan.markdown", "plan_table",
                  f"table row at line {number} must have {table_width} cells", table_width, len(cells))
        previous_width = len(cells)


def plan_revision(markdown: str) -> str:
    """Validate the plan and derive its revision without normalizing its text."""
    field = "card.plan.markdown"
    if not isinstance(markdown, str):
        _fail(field, "card_text_type", "must be a string")
    try:
        raw = markdown.encode("utf-8")
    except UnicodeEncodeError:
        _fail(field, "plan_utf8", "must be valid UTF-8")
    if len(raw) > PLAN_MAX_BYTES:
        _fail(field, "plan_size", "exceeds the UTF-8 byte limit", PLAN_MAX_BYTES, len(raw))
    if not markdown.strip():
        _fail(field, "card_text_empty", "must contain nonblank text")
    if "\x00" in markdown:
        _fail(field, "plan_nul", "must not contain NUL")
    # A tag that starts a line opens an HTML block even when nothing closes it.
    if (re.search(r"""<[!?]|</?[A-Za-z][A-Za-z0-9-]*(?=[\s/>])(?:[^<>"']|"[^"]*"|'[^']*')*>""", markdown)
            or re.search(r"^ {0,3}</?[A-Za-z][A-Za-z0-9-]*(?=[\s/>]|$)", markdown, re.MULTILINE)):
        _fail(field, "plan_html", "use Markdown without raw HTML")
    _check_plan_tables(markdown)
    return hashlib.sha256(raw).hexdigest()


def _check_kind_rules(card: dict, response_mode: str, options: list) -> None:
    kind = card["kind"]
    if kind not in KINDS:
        _fail("card.kind", "card_kind", "must be approval, decision, action, input, check or review")
    if "plan" in card and kind != "decision":
        _fail("card.plan", "card_plan_forbidden", "is only for a decision card")
    subkind = card.get("subkind")
    if "subkind" in card and subkind not in SUBKINDS.get(kind, ()):
        _fail("card.subkind", "card_subkind", f"is not a subkind of {kind}")
    report = kind == "review" and subkind == "report"
    if "report" in card and not report:
        _fail("card.report", "card_report_forbidden", "is only for a review card of subkind report")
    if report and "report" not in card:
        _fail("card.report", "card_report_required", "a report review names the report under review")
    secret = kind == "input" and subkind == "secret"
    view = kind == "input" and subkind == "secret_view"
    if "secret" in card and not secret:
        _fail("card.secret", "secret_forbidden", "is only for an input card of subkind secret")
    if "secret_view" in card and not view:
        _fail("card.secret_view", "secret_view_forbidden", "is only for an input card of subkind secret_view")
    if view:
        _check_secret_view_envelope(card, response_mode, options)
        return
    if secret:
        _check_secret_envelope(card, response_mode, options)
    elif kind == "input":
        if response_mode != "free_text":
            _fail("response_mode", "card_response_mode", "an input card uses free_text")
        if options:
            _fail("options", "card_options", "an input card has no options", 0, len(options))
    else:
        allowed = ("single_choice", "multi_choice") if kind == "decision" else ("single_choice",)
        if response_mode not in allowed:
            _fail("response_mode", "card_response_mode", f"a {kind} card uses {' or '.join(allowed)}")
    if subkind == "routine" and len(options) != 2:
        _fail("options", "card_options", "a routine approval has exactly two options", 2, len(options))
    if report and len(options) != len(REPORT_OPTIONS):
        _fail("options", "card_options", "a report review has exactly three options", len(REPORT_OPTIONS), len(options))
    elif report and [option.get("value") for option in options] != list(REPORT_OPTIONS):
        _fail("options", "report_options", "a report review has the options accept, reject and feedback, in that order")
    elif kind == "review" and not report and len(options) != 1:
        _fail("options", "card_options", "a review has exactly one option, the approval", 1, len(options))
    if "recommended" in card:
        values = [option.get("value") for option in options]
        if kind in ("check", "review") or subkind == "routine":
            _fail("card.recommended", "card_recommended", f"is not allowed on this card ({kind})")
        if response_mode != "single_choice":
            _fail("card.recommended", "card_recommended", "is only for a single_choice question")
        if card["recommended"] not in values:
            _fail("card.recommended", "card_recommended", "must be the value of one of the options")
    if "input" in card:
        if secret:
            pass  # refused in _check_secret_envelope
        elif kind != "input" and not (kind == "action" and subkind == "code"):
            _fail("card.input", "card_input_forbidden", "is only for an input card or a code action")
    elif kind == "input" and not secret:
        _fail("card.input", "card_input_required", "an input card must say what to enter")
    if "design" in card:
        if kind != "review" or report:
            _fail("card.design", "card_design_forbidden", "is only for a review card of a design")
    elif kind == "review" and not report:
        _fail("card.design", "card_design_required", "a review card names the design under review")


def validate_question_card(card: Any, *, response_mode: str, options: list) -> dict:
    """Check ``card`` against the contract and the question's mode and options; return it."""
    if not isinstance(card, dict):
        _fail("card", "card_type", "must be an object")
    if "v" not in card:
        _fail("card.v", "card_missing_key", "is required")
    if isinstance(card["v"], bool) or not isinstance(card["v"], int) or card["v"] != CARD_VERSION:
        _fail("card.v", "card_version", f"must be the integer {CARD_VERSION}")
    if "kind" not in card:
        _fail("card.kind", "card_missing_key", "is required")
    _object(card, "card", required=("v", "kind"), optional=(
        "subkind", "recommended", "deadline", "blocks", "blocks_after", "input", "design", "report", "secret",
        "secret_view", "plan"))
    _check_options(options, response_mode)
    _check_kind_rules(card, response_mode, options)
    if "plan" in card:
        plan = _object(card["plan"], "card.plan", required=("markdown", "revision"))
        if plan["revision"] != plan_revision(plan["markdown"]):
            _fail("card.plan.revision", "plan_revision", "must match the lowercase SHA-256 of the plan bytes")
    if "deadline" in card:
        _text(card["deadline"], "card.deadline", DEADLINE_MAX)
    for i, block in enumerate(_list(card.get("blocks", []), "card.blocks", 0, BLOCKS_MAX)):
        _block(block, f"card.blocks[{i}]")
    for i, block in enumerate(_list(card.get("blocks_after", []), "card.blocks_after", 0, BLOCKS_AFTER_MAX)):
        _block(block, f"card.blocks_after[{i}]", text_only=True)
    if "input" in card:
        _input(card["input"])
    if "secret" in card:
        _secret(card["secret"])
    if "secret_view" in card:
        _secret_view(card["secret_view"])
    if "design" in card:
        _design(card["design"])
    if "report" in card:
        _report(card["report"])
    return card


def check_report_at_ask(report: dict, row: dict | None, *, may_read: bool, open_card_ids: list[str]) -> None:
    """The asset checks of a report card, run once when it is asked and never on delivery.

    ``row`` is the report row named by ``report`` (``None`` when there is none), ``may_read``
    says whether the asker owns the row or shares its spec_id, and ``open_card_ids`` lists the
    other open questions (Later included) whose card names the same row.
    """
    field = "card.report"
    if row is None:
        _fail(f"{field}.asset_id", "report_missing", "names no published report on this host")
    if row.get("content_type") != "report":
        _fail(f"{field}.asset_id", "report_not_report", "names an asset that is not a report")
    if not may_read:
        _fail(f"{field}.asset_id", "report_unauthorized",
              "names a report the asker neither published nor shares a spec with")
    if row.get("revision") != report.get("revision"):
        _fail(f"{field}.revision", "report_stale", "is not the current publication of the report",
              row.get("revision"), report.get("revision"))
    if open_card_ids:
        _fail(f"{field}.asset_id", "report_card_open",
              f"already has an open question, {open_card_ids[0]}; answer or wait for it first")


def collect_blobs(card: dict, options: list) -> list[dict]:
    """Every blob a card names (block pictures, option pictures, review screens), in order."""
    found: list[dict] = []
    for block in (card.get("blocks") or []):
        if isinstance(block, dict) and block.get("type") == "image":
            found.append(block["blob"])
    for option in options:
        image = option.get("image") if isinstance(option, dict) else None
        if isinstance(image, dict):
            found.append(image["blob"])
    for screen in ((card.get("design") or {}).get("screens") or []):
        found.append(screen["blob"])
    return found
