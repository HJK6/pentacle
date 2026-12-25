"""Lane symbols from the shared chat-core table: matching, suggestions and the typed refusal."""
from __future__ import annotations

import difflib
import json
import logging
import re
from functools import lru_cache
from pathlib import Path

TABLE = json.loads((Path(__file__).resolve().parents[2] / "pentacle-chat-core/lane_icons.json").read_text())
_KEYS = [item["key"] for item in TABLE["icons"]]
LANE_ICON_KEYS = frozenset(_KEYS)
BACKFILL_DEFAULT = "flag"
SUGGESTION_LIMIT = 5
log = logging.getLogger(__name__)


class LaneIconRefused(ValueError):
    """A lane or project write without a valid symbol. ``str()`` is the sentence, never the code."""

    def __init__(self, code: str, sentence: str, suggestions: list[str]):
        self.code, self.suggestions = code, suggestions
        super().__init__(sentence)


def validate_icon(value: str | None) -> str | None:
    """Goals only: a goal may have no symbol."""
    if value is not None and (not isinstance(value, str) or value not in LANE_ICON_KEYS):
        raise ValueError("work_lane_icon_invalid")
    return value


def _is_form_of(token: str, word: str) -> bool:
    if token == word or token in (word + "s", word + "es", word + "ing", word + "ed"):
        return True
    if word.endswith("e") and token in (word[:-1] + "ing", word + "d"):
        return True
    return word.endswith("y") and token == word[:-1] + "ies"


def match_icons(text: str | None) -> list[str]:
    """Keys whose key or keywords match a whole word of the text, best score first, then table order."""
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    scored = []
    for index, item in enumerate(TABLE["icons"]):
        words = (item["key"], *item["keywords"])
        score = sum(1 for token in tokens if any(_is_form_of(token, word) for word in words))
        if score:
            scored.append((-score, index, item["key"]))
    return [key for _, _, key in sorted(scored)]


def suggest_icons(requested: str | None, title: str | None) -> list[str]:
    """Close matches: keys spelled like the request, then its words, then the title's words."""
    out = difflib.get_close_matches((requested or "").lower(), _KEYS, n=3, cutoff=0.75)
    for key in match_icons(requested) + match_icons(title):
        if key not in out:
            out.append(key)
    return out[:SUGGESTION_LIMIT]


def backfill_icon(title: str | None) -> str:
    """Symbol for an old row that has none: the best title match, else one plain default."""
    return (match_icons(title) or [BACKFILL_DEFAULT])[0]


def require_icon(value: object, title: str | None, *, code: str | None = None) -> str:
    """The key, or a typed refusal naming ``title``. ``code`` replaces both lane codes."""
    if isinstance(value, str) and value in LANE_ICON_KEYS:
        return value
    missing = value is None or (isinstance(value, str) and not value.strip())
    suggestions = suggest_icons(value if isinstance(value, str) and not missing else None, title)
    if missing:
        head = f'Choose a symbol for "{title}".'
    else:
        shown = f'"{value[:40]}"' if isinstance(value, str) else json.dumps(value, default=str)[:40]
        head = f'{shown} is not a lane symbol. Choose one for "{title}".'
    tail = f"Close matches: {', '.join(suggestions)}." if suggestions else "No close match."
    raise LaneIconRefused(code or ("work_lane_icon_required" if missing else "work_lane_icon_invalid"),
                          f"{head} {tail} See all with: agent-orch work-lane icons", suggestions)


@lru_cache(maxsize=128)
def _warn_unknown(value: str) -> None:
    log.warning("unknown legacy work lane icon; projecting null")


def resolve_icon(value: str | None) -> str | None:
    """The stored key when the table has it, else null. The title is never read."""
    if value is None or value in LANE_ICON_KEYS:
        return value
    _warn_unknown(str(value))
    return None
