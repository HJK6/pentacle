"""Pure readiness and submission predicates for provider pane text.

The functions in this module have no I/O.  They recognize stable prompt,
reset-menu, submission, and draft shapes in captured text so callers can keep
provider interaction behind an explicit adapter.
"""

from __future__ import annotations

import re
import shlex

_CLAUDE_PERMISSION_FOOTERS = (
    "⏵⏵ bypass permissions",
    "⏸ manual mode on",
    "⏵⏵ accept edits on",
    "⏸ plan mode on",
    "⏵⏵ auto mode on",
)
_CODEX_MODEL_FOOTER = re.compile(
    r"gpt-[\w.-]+\s+(?:default|minimal|low|medium|high|xhigh|max|ultra)(?:\s+·\s+[^\n]+)?", re.I,
)


# A Codex reset interstitial is an operator-only decision point: accepting it
# consumes provider quota, so automated input stops while that surface replaces
# the composer.  Availability text may remain in scrollback after the normal
# composer returns and must not disable the seat.  Keep the value stable because
# it is persisted in session/outcome state and distinguishes the block from an
# ordinary boot timeout.
CODEX_RESET_BLOCKED = "reset_blocked"
# Exact labels from a provider's ``usage-menu`` and
# ``rate-limit-reset-confirmation`` surfaces. Keep these labels synchronized with the adapter.
_CODEX_RESET_MENU_TITLE = "view account usage or redeem an earned reset"
_CODEX_RESET_MENU_OPTIONS = frozenset({"show usage", "redeem usage limit reset"})
_CODEX_RESET_CONFIRM_TITLE = "use this reset?"
_CODEX_RESET_CONFIRM_OPTIONS = frozenset({"yes, use reset", "no, go back"})


def codex_reset_interstitial_visible(pane_text: str) -> bool:
    """Recognize the current ``/usage`` menu or reset confirmation surface."""
    lines = (pane_text or "").splitlines()[-48:]
    normalized: list[str] = []
    for line in lines:
        choice = re.sub(r"^[\s›❯>•●○◉✓-]+", "", line).strip().casefold()
        choice = re.sub(r"^\d+[.)]\s*", "", choice).rstrip(".")
        normalized.append(re.sub(r"\s+", " ", choice))
    choices = set(normalized)
    surface = (
        _CODEX_RESET_MENU_TITLE in choices
        and bool(_CODEX_RESET_MENU_OPTIONS & choices)
    ) or (
        _CODEX_RESET_CONFIRM_TITLE in choices
        and bool(_CODEX_RESET_CONFIRM_OPTIONS & choices)
    )
    if not surface:
        return False
    reset_choices = _CODEX_RESET_MENU_OPTIONS | _CODEX_RESET_CONFIRM_OPTIONS
    surface_indexes = [
        index for index, choice in enumerate(normalized)
        if choice in reset_choices
        or choice in {_CODEX_RESET_MENU_TITLE, _CODEX_RESET_CONFIRM_TITLE}
    ]
    later_composer = any(
        index > max(surface_indexes)
        and line.strip().startswith(("›", "❯"))
        and normalized[index] not in reset_choices
        for index, line in enumerate(lines)
    )
    return not later_composer


_LIST_CHOICE = re.compile(r"\s*[›❯]\s*\d+[.)]\s")
_DIVIDER = re.compile(r"\s*─{8,}")


def choice_list_open(pane_text: str) -> bool:
    """A numbered choice is marked where the input line would be, so Enter would accept it.

    One rule for every list. A draft can look the same, but the input line stands
    between two dividers or above the status line of its program."""
    lines = [line for line in (pane_text or "").splitlines() if line.strip()]
    marked = [i for i, line in enumerate(lines) if line.lstrip().startswith(("›", "❯"))]
    if not marked or not _LIST_CHOICE.match(lines[marked[-1]]):
        return False
    above, below = lines[:marked[-1]], lines[marked[-1] + 1:]
    if any(_CODEX_MODEL_FOOTER.match(line.strip()) or line.strip().startswith(_CLAUDE_PERMISSION_FOOTERS)
           for line in below):
        return False
    return not (above and _DIVIDER.match(above[-1]) and any(_DIVIDER.match(line) for line in below))


def codex_trust_dialog_visible(pane_text: str) -> bool:
    """Current and legacy trust chrome, excluding passive composer history."""
    lines = (pane_text or "").splitlines()[-48:]
    markers = ("trust this folder", "trust and continue",
               "do you trust the contents of this directory?")
    hits = [i for i, line in enumerate(lines)
            if any(marker in line.casefold() for marker in markers)]
    return bool(hits) and not any(
        i > max(hits) and line.lstrip().startswith(("›", "❯"))
        for i, line in enumerate(lines))


def codex_tui_readiness(pane_text: str) -> str:
    """Classify current Codex chrome, ignoring passive reset text in history."""
    if codex_reset_interstitial_visible(pane_text):
        return CODEX_RESET_BLOCKED
    if codex_tui_ready(pane_text):
        return "ready"
    return "not_ready"


def codex_composer_empty(pane_text: str) -> bool:
    """Prove an empty Codex composer, retaining dim-placeholder SGR evidence.

    Unknown styling fails closed. Plain captures cannot distinguish a hint
    from a human draft, so a nonempty plain input is never accepted.
    """
    sgr = re.compile(r"\x1b\[([0-9;]*)m")
    lines = pane_text.splitlines()
    if any(_CODEX_NATIVE_QUEUE_HEADER_RE.match(sgr.sub("", line).strip()) for line in lines[-40:]):
        return False
    inputs = [i for i, line in enumerate(lines)
              if sgr.sub("", line).lstrip().startswith(("›", "❯"))]
    if not inputs or not codex_tui_ready(sgr.sub("", pane_text)):
        return False
    first = lines[inputs[-1]]
    # Split after the caret without throwing away the styles following it.
    marker = max(first.find("›"), first.find("❯"))
    content = first[marker + 1:]
    dim = False
    cursor = 0
    for match in sgr.finditer(content):
        if content[cursor:match.start()].strip() and not dim:
            return False
        codes = [int(c or "0") for c in (match.group(1) or "0").split(";")]
        index = 0
        while index < len(codes):
            code = codes[index]
            if code in (38, 48, 58):
                # Extended-color mode/components are parameters, not SGR
                # attributes: the 2 in 38;2;R;G;B never means faint.
                if index + 1 >= len(codes) or codes[index + 1] not in (2, 5):
                    return False
                size = 5 if codes[index + 1] == 2 else 3
                if index + size > len(codes):
                    return False
                index += size
                continue
            if code in (0, 22):
                dim = False
            elif code == 2:
                dim = True
            index += 1
        cursor = match.end()
    if content[cursor:].strip() and not dim:
        return False
    if "\x1b" in sgr.sub("", content):
        return False
    # The final model/effort footer must be the ONLY nonblank row below
    # the composer. Even punctuation or a model-looking wrapped row is a
    # possible draft. Unknown/footer-wrapped layouts defer automatic input.
    below = [sgr.sub("", line).strip() for line in lines[inputs[-1] + 1:]
             if sgr.sub("", line).strip()]
    if len(below) != 1 or not _CODEX_MODEL_FOOTER.fullmatch(below[0]):
        return False
    return True


CLAUDE_FOLDER_TRUST_REQUIRED = "claude_folder_trust_required"
_CLAUDE_TRUST_TITLE = re.compile(
    r"quick safety check(?::.*)?|do you trust this folder\??", re.I,
)
_CLAUDE_TRUST_CHOICE = re.compile(
    r"(?:[❯›>]\s*)?(?:[12][.)]\s*)?(?:yes, i trust this folder|no, exit)", re.I,
)
CLAUDE_PERMISSION_MODE_REQUIRED = "claude_permission_mode_required"
_CLAUDE_PERMISSION_TITLE = re.compile(r"warning: claude code running in bypass permissions mode", re.I)
_CLAUDE_PERMISSION_CHOICE = re.compile(
    r"(?:[❯›>]\s*)?(?:[12][.)]\s*)?(?:no, exit|yes, i accept)", re.I,
)
#: Only the person at this computer may answer these. The service never does.
CLAUDE_QUESTIONS = frozenset({CLAUDE_FOLDER_TRUST_REQUIRED, CLAUDE_PERMISSION_MODE_REQUIRED})


CODEX_SIGN_IN_REQUIRED = "codex_sign_in_required"
#: A start that ends with one of these goes on only after a person did something at that computer.
NEEDS_PERSON = CLAUDE_QUESTIONS | {CODEX_SIGN_IN_REQUIRED}


def codex_sign_in_visible(pane_text: str) -> bool:
    lowered = pane_text.casefold()
    return "welcome to codex" in lowered and "sign in with chatgpt" in lowered and not codex_tui_ready(pane_text)


def start_help(code: str, host: str, folder: str) -> str:
    """What the person has to do before the next start. One Claude command asks both questions."""
    place = "on this computer" if host == "local" else f"on {host}"
    if code == CODEX_SIGN_IN_REQUIRED:
        return f"Codex is not signed in {place}. In a terminal there run: codex. Sign in, close it with /quit, then try again."
    return (f"Claude asks two questions before Pentacle can use it here. In a terminal {place} run: "
            f"cd {shlex.quote(folder)} && claude --dangerously-skip-permissions. The second question lets agents work "
            "without asking before each step. Accept both with the arrow keys and Enter, type /exit, then try again.")


def claude_tui_readiness(pane_text: str) -> str:
    """Classify the current Claude composer or one of its two questions."""
    # A booted Claude TUI in bypass mode persistently renders the
    # permission-mode footer and an input caret; the welcome banner scrolls
    # off and newer TUIs omit it, so it must not be required (earlier fix note).
    # Managed installations may forbid bypass mode. Claude then renders an
    # explicit policy warning plus the normal manual-mode composer. That is a
    # usable chat surface (individual tool approvals remain provider-owned),
    # not a boot failure. The trust/login dialogs remain excluded.
    lowered = pane_text.casefold()
    if "sign in to continue" in lowered or "log in to continue" in lowered:
        return "not_ready"
    if "quick safety check" in lowered or "do you trust this folder" in lowered:
        lines = [line.strip() for line in pane_text.splitlines()]
        titles = [i for i, line in enumerate(lines) if _CLAUDE_TRUST_TITLE.fullmatch(line)]
        if titles:
            after_title = lines[titles[-1] + 1:]
            choices = [i for i, line in enumerate(after_title) if _CLAUDE_TRUST_CHOICE.fullmatch(line)]
            after_dialog = after_title[choices[-1] + 1:] if choices else after_title
            # The selected choice also starts with ❯. Only a later caret
            # with permission chrome proves the dialog is in scrollback.
            if not (any(line.startswith("❯") for line in after_dialog)
                    and any(line.startswith(_CLAUDE_PERMISSION_FOOTERS) for line in after_dialog)):
                return CLAUDE_FOLDER_TRUST_REQUIRED if choices else "not_ready"
        elif "quick safety check:" in lowered or "do you trust this folder" in lowered:
            return "not_ready"
    lines = [line.strip() for line in pane_text.splitlines()]
    titles = [i for i, line in enumerate(lines) if _CLAUDE_PERMISSION_TITLE.fullmatch(line)]
    if titles:
        after_title = lines[titles[-1] + 1:]
        choices = [i for i, line in enumerate(after_title) if _CLAUDE_PERMISSION_CHOICE.fullmatch(line)]
        after_dialog = after_title[choices[-1] + 1:] if choices else after_title
        if not (any(line.startswith("❯") for line in after_dialog)
                and any(line.startswith(_CLAUDE_PERMISSION_FOOTERS) for line in after_dialog)):
            return CLAUDE_PERMISSION_MODE_REQUIRED if choices else "not_ready"
    if "⏵⏵ bypass permissions" in pane_text and "❯" in pane_text:
        return "ready"
    managed_manual = (
        "bypass permissions mode was disabled by settings" in lowered
        and "claude code" in lowered
        and any(line.strip() == "❯" for line in pane_text.splitlines())
    )
    return "ready" if managed_manual else "not_ready"


def claude_prompt_ready(pane_text: str) -> bool:
    return claude_tui_readiness(pane_text) == "ready"


_BOOT_SCREEN_LABELS = frozenset({
    "Claude Code", "OpenAI Codex", "Gemini CLI",
    "Quick safety check", "Do you trust this folder?", "Yes, I trust this folder", "No, exit",
    "WARNING: Claude Code running in Bypass Permissions mode", "Yes, I accept",
    "Sign in to continue", "Log in to continue", "Press Enter to continue",
    "Bypass permissions mode was disabled by settings",
})


def redacted_boot_screen(pane_text: str) -> str:
    """Retain up to 12 nonblank rows and 512 UTF-8 bytes of fixed UI labels."""
    rows: list[str] = []
    remaining = 512
    for line in reversed(pane_text.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        row = stripped if stripped in _BOOT_SCREEN_LABELS else "[redacted]"
        cost = len(row.encode("utf-8")) + bool(rows)
        if len(rows) == 12 or cost > remaining:
            break
        rows.append(row)
        remaining -= cost
    return "\n".join(reversed(rows)) if rows else "[unavailable]"


# The Claude CLI, after an in-place self-update, renders a persistent banner
# line below the permission footer until the process restarts (observed:
# "✔ Update installed · Restart to update/apply"). It is provider chrome, not a draft.
# It must be recognised ONLY in that structural position — below the permission
# footer — so the same text typed into the composer, or wrapped above the
# footer, is still treated as a draft and fails closed.
_CLAUDE_UPDATE_FOOTERS = {
    "Update installed · Restart to update",
    "Update installed · Restart to apply",
    "Update installed · /restart to apply",
}


def _is_claude_update_footer(content: str) -> bool:
    # Tolerate the leading status glyph (✔/✓) and the spacing the TUI uses to
    # right-align the banner; require the exact banner text otherwise.
    return content.lstrip("✔✓ ").strip() in _CLAUDE_UPDATE_FOOTERS


def claude_composer_empty(pane_text: str) -> bool:
    """Conservatively prove the current Claude composer contains no draft.

    The prompt marker may appear in history, so inspect the last one and allow
    only the persistent divider and permission footer below it, plus the CLI
    self-update banner and main-selected agent roster below that footer. Unknown
    chrome fails closed rather than risking a slash command appended to a user
    draft.
    """
    lines = pane_text.splitlines()
    start = _last_claude_input_start(lines)
    if start is None or lines[start].strip() != "❯":
        return False
    seen_lower_divider = False
    seen_permission_footer = False
    seen_main = False
    agent_rows = 0
    for line in lines[start + 1:]:
        content = line.strip()
        if not content:
            continue
        if set(content) == {"─"} and not seen_permission_footer:
            seen_lower_divider = True
            continue
        if not seen_main and content.startswith(_CLAUDE_PERMISSION_FOOTERS):
            seen_permission_footer = True
            continue
        if seen_permission_footer and _is_claude_update_footer(content):
            continue
        # Native background-agent chrome lives below the composer box and
        # footer. Never accept these same glyphs inside the composer, a partial
        # panel, or a panel with another thread selected. Descriptions are opaque.
        if seen_lower_divider and seen_permission_footer:
            if content == "⏺ main" and not seen_main:
                seen_main = True
                continue
            if seen_main and content.startswith("◯ ") and content[2:].strip():
                agent_rows += 1
                continue
        return False
    return not seen_main or agent_rows > 0


def _codex_input_line(line: str) -> bool:
    return line.strip().startswith(("›", "❯"))


def _strip_codex_input_marker(line: str) -> str:
    stripped = line.strip()
    if stripped.startswith(("›", "❯")):
        return stripped[1:].lstrip()
    return stripped


def codex_tui_ready(pane_text: str) -> bool:
    """Return true only for a safely consumable Codex prompt (earlier docstring:
    the welcome banner scrolls out, so readiness keys on the bottom input and
    persistent chrome; negative guards stay conservative — a busy turn,
    trust/login flow, or bare shell must never receive a paste).

    Readiness does NOT key on the input-line TEXT: codex 0.146 rotates its greyed
    placeholder examples (observed live: "Improve documentation in @filename"),
    and an earlier allow-list of the then-known examples read every ready TUI
    that drew an unlisted placeholder as boot_not_ready — success ≈ P(a known
    example was drawn), the ~40% spawn flap (spec
    pentacle__spawn_codex_boot_not_ready_flaky). A prompt-shaped `›`/`❯` input
    line plus codex chrome is ready; the negative guards below (trust dialog,
    login, working/thinking, esc-to-interrupt) are the real safety and stay
    unchanged — boot readiness runs before any paste, so the composer is
    empty-or-placeholder and its text carries no readiness signal."""
    if codex_reset_interstitial_visible(pane_text):
        return False
    lines = pane_text.splitlines()
    input_indexes = [index for index, line in enumerate(lines) if _codex_input_line(line)]
    input_lines = [lines[index] for index in input_indexes]
    if not input_lines:
        return False

    lowered = pane_text.lower()
    recent_input_context = "\n".join(lines[max(0, input_indexes[-1] - 12):]).lower()
    dialog_markers = (
        "do you trust the contents of this directory?",
        "press enter to continue",
    )
    persistent_unsafe_markers = (
        "sign in to codex",
        "log in to codex",
        "login required",
    )
    last_input_index = input_indexes[-1]
    for index, line in enumerate(lines[:last_input_index]):
        if not any(marker in line.lower() for marker in dialog_markers):
            continue
        if not any(
            "openai codex" in later.lower() or later.strip().startswith("• ")
            for later in lines[index + 1: last_input_index]
        ):
            return False
    if any(marker in lowered for marker in persistent_unsafe_markers):
        return False

    if re.search(r"(?m)^\s*(?:•\s*)?(?:working|thinking|running)(?:\s|\()", recent_input_context):
        return False
    if "esc to interrupt" in recent_input_context:
        return False
    if "waiting for agents" in recent_input_context and "finished waiting" not in recent_input_context:
        return False

    has_startup_chrome = "openai codex" in lowered or "codex" in lowered
    has_completed_turn_chrome = any(line.strip().startswith("• ") for line in lines)
    has_codex_footer = any("gpt-" in line.lower() for line in lines)
    return has_startup_chrome or has_completed_turn_chrome or has_codex_footer


def codex_tui_session_visible(pane_text: str) -> bool:
    """Return true for an idle composer or an actively working Codex turn."""
    if codex_reset_interstitial_visible(pane_text):
        return False
    if codex_tui_ready(pane_text):
        return True
    recent = "\n".join((pane_text or "").splitlines()[-24:]).casefold()
    has_chrome = "openai codex" in recent or "gpt-" in recent
    return has_chrome and (
        "esc to interrupt" in recent
        or re.search(r"(?m)^\s*(?:•\s*)?(?:working|thinking|running)(?:\s|\()", recent)
        is not None
    )


# -- Gemini -------------------------------------------------------------------
# gemini-cli v0.65 pane shapes: the bottom-most `> ` line is always the live
# composer. idle: composer + placeholder over the footer; draft: the prompt IS
# the composer; submitted: the prompt is echoed above while the composer
# returns to the placeholder (maybe with a `Thinking...` line between).


def _gemini_composer_index(lines: list[str]) -> int | None:
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].lstrip().startswith("> "):
            return index
    return None


def _gemini_composer_block(lines: list[str], composer_index: int) -> str:
    """The composer's text: its `> ` line plus wrapped continuation lines up to
    the next divider, which closes the composer box above the footer."""
    parts = [lines[composer_index].lstrip().removeprefix(">").strip()]
    for line in lines[composer_index + 1:]:
        stripped = line.strip()
        if not stripped or set(stripped) <= set("▀▄─"):
            break
        if stripped.startswith(("workspace (", "Shift+Tab", "? for shortcuts", "> ")):
            break
        parts.append(stripped)
    return " ".join(part for part in parts if part)


def gemini_prompt_ready(pane_text: str) -> bool:
    """The Gemini TUI is up and can accept input: its status footer and an
    active composer line are both on screen."""
    lines = pane_text.splitlines()
    return (
        any(line.lstrip().startswith("workspace (") for line in lines)
        and _gemini_composer_index(lines) is not None
    )


def gemini_prompt_in_active_draft(pane_text: str, prompt: str) -> bool:
    """True when `prompt` sits UNSUBMITTED in gemini's active composer."""
    lines = pane_text.splitlines()
    composer_index = _gemini_composer_index(lines)
    if composer_index is None:
        return False
    needle = _normalize_for_claude_pane_match(prompt)
    if not needle:
        return False
    composer = _normalize_for_claude_pane_match(_gemini_composer_block(lines, composer_index))
    return needle in composer


def gemini_prompt_submitted(pane_text: str, prompt: str) -> bool:
    """True once `prompt` has been SUBMITTED to a gemini TUI: it is echoed as
    an earlier `> ` transcript line while the composer holds newer content
    (the placeholder), or the pane shows a turn-error marker."""
    return bool(_gemini_matching_echoes(pane_text, prompt))


def _gemini_matching_echoes(pane_text: str, prompt: str) -> tuple[str, ...]:
    """Match complete wrapped prompt echoes, never an unrelated history delta."""
    lines = pane_text.splitlines()
    composer_index = _gemini_composer_index(lines)
    if composer_index is None:
        return ()
    needle = _normalize_for_claude_pane_match(prompt)
    if not needle:
        return ()
    matches = []
    for index, line in enumerate(lines[:composer_index]):
        if not line.lstrip().startswith("> "):
            continue
        echo = _normalize_for_claude_pane_match(_gemini_composer_block(lines, index))
        if echo == needle:
            matches.append(echo)
    return tuple(matches)


READY_PREDICATES = {
    "claude": claude_prompt_ready,
    "codex": codex_tui_ready,
    "gemini": gemini_prompt_ready,
}


# -- submission predicates (Submission predicates) ---------------------
#
# A pane ECHO of a pasted brief proves the paste LANDED, never that Enter
# SUBMITTED it: a short brief sitting unsubmitted in the input box echoes
# identically to a submitted one (an initial-prompt delivery race — spawn.ok with
# an idle pane and nothing delivered). These pure predicates read a capture
# STRUCTURALLY to tell the two apart, so they work over a local OR an ssh
# capture — the transcript probe is local-only, so this is the only submission
# proof available for a remote spawn. `*_submitted` = proof of submission;
# `*_in_active_draft` = proof of NON-submission (the brief sits in the input
# draft with no reply marker after it), the fact that lifts the #16 re-send ban.


def _normalize_for_claude_pane_match(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _claude_prompt_in_lines(lines: list[str], prompt: str) -> bool:
    needle = _normalize_for_claude_pane_match(prompt)
    if not needle:
        return False
    return needle in _normalize_for_claude_pane_match("\n".join(lines))


def _last_claude_input_start(lines: list[str]) -> int | None:
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].strip().startswith("❯"):
            return index
    return None


def _claude_post_submit_marker_after(lines: list[str], input_start: int) -> bool:
    return any(
        line.strip().startswith(("✻ ", "✶ ", "✳ ", "⏺ ", "⎿ ", "● "))
        for line in lines[input_start + 1:]
    )


def claude_prompt_submitted(pane_text: str, prompt: str) -> bool:
    """True once `prompt` has been SUBMITTED to a claude TUI (moved into the
    history above the input caret, or answered by a reply marker), not merely
    pasted into the active draft."""
    if "API Error:" in pane_text:
        return True
    lines = pane_text.splitlines()
    input_start = _last_claude_input_start(lines)
    if input_start is None:
        return _claude_prompt_in_lines(lines, prompt)
    if _claude_prompt_in_lines(lines[:input_start], prompt):
        return True
    if not _claude_prompt_in_lines(lines[input_start:], prompt):
        return False
    return _claude_post_submit_marker_after(lines, input_start)


_CLAUDE_NATIVE_QUEUE_HINT = "ctrl+x ctrl+s to send now"


def claude_prompt_in_native_queue(pane_text: str, prompt: str) -> bool:
    """True when `prompt` sits in Claude Code's native queued-message region.

    Input sent while a turn runs is held above the spinner as ``❯ <text>``
    followed by the hint ``ctrl+x ctrl+s to send now`` (Claude Code 2.1.x) and
    only becomes a turn when the current one ends. Such a prompt also satisfies
    `claude_prompt_submitted` (it sits above the composer caret), so this
    predicate is what tells "queued" apart from "submitted".
    """
    lines = pane_text.splitlines()
    input_start = _last_claude_input_start(lines)
    history = lines if input_start is None else lines[:input_start]
    for index, line in enumerate(history):
        if line.strip().lower() != _CLAUDE_NATIVE_QUEUE_HINT:
            continue
        block: list[str] = []
        for candidate in reversed(history[:index]):
            stripped = candidate.strip()
            if not stripped or stripped.startswith(_CLAUDE_SUBMISSION_MARKERS) or set(stripped) == {"─"}:
                break
            block.insert(0, candidate)
            if stripped.startswith("❯") and not candidate.startswith(" "):
                # Keep walking: several queued messages stack above one hint.
                continue
        if not any(item.strip().startswith("❯") for item in block):
            continue
        queued = [item.strip().removeprefix("❯").strip() for item in block]
        if _claude_prompt_in_lines(queued, prompt) or _claude_active_draft_has_collapsed_paste(queued, 0):
            return True
    return False


def prompt_in_native_queue(pane_text: str, prompt: str, provider: str) -> bool:
    """Provider dispatch for native-queue detection after a delivered paste."""
    if provider == "gemini":
        return False
    if provider == "claude":
        return claude_prompt_in_native_queue(pane_text, prompt)
    if provider == "codex":
        return _codex_prompt_in_native_queue(pane_text, prompt)
    return False


def _claude_active_draft_has_collapsed_paste(lines: list[str], input_start: int) -> bool:
    return any(
        re.search(r"\[Pasted text #\d+(?: [^\]]*)?\]", line)
        for line in lines[input_start:]
    )


def claude_prompt_in_active_draft(pane_text: str, prompt: str) -> bool:
    """True when `prompt` is sitting UNSUBMITTED in claude's active input draft
    (proof of non-delivery: the brief is on screen, in the box, no reply marker
    after it). A collapsed paste in the draft counts — its text is hidden but
    the block IS the unsubmitted brief."""
    lines = pane_text.splitlines()
    input_start = _last_claude_input_start(lines)
    if input_start is None:
        return False
    if _claude_active_draft_has_collapsed_paste(lines, input_start):
        return True
    if _claude_prompt_in_lines(lines[:input_start], prompt):
        return False
    if not _claude_prompt_in_lines(lines[input_start:], prompt):
        return False
    return not _claude_post_submit_marker_after(lines, input_start)


def claude_command_exactly_in_active_draft(pane_text: str, command: str) -> bool:
    """Allow Enter recovery only for the fully visible, sole active command.

    Claude's ``[Pasted text #N]`` placeholder hides the pasted bytes and cannot
    establish which text Enter would submit. A partial or mixed draft likewise
    leaves the possible input fenced for human review.
    """
    lines = pane_text.splitlines()
    start = _last_claude_input_start(lines)
    if start is None:
        return False
    draft = [lines[start].strip().removeprefix("❯").strip()]
    for line in lines[start + 1:]:
        content = line.strip()
        if not content or set(content) == {"─"}:
            continue
        if content.startswith(_CLAUDE_PERMISSION_FOOTERS):
            break
        if content.startswith(("✻ ", "✶ ", "✳ ", "⏺ ", "⎿ ", "● ")):
            return False
        draft.append(content)
    visible = _normalize_for_claude_pane_match(" ".join(draft))
    return visible == _normalize_for_claude_pane_match(command)


def _normalize_for_codex_pane_match(text: str) -> str:
    out = []
    for line in text.splitlines():
        collapsed = re.sub(r"[^\S\n]+", " ", _strip_codex_input_marker(line)).strip()
        if collapsed:
            out.append(collapsed)
    return "\n".join(out)


def _codex_prompt_in_lines(lines: list[str], prompt: str) -> bool:
    needle = _normalize_for_codex_pane_match(prompt)
    if not needle:
        return False
    haystack = _normalize_for_codex_pane_match("\n".join(lines))
    if needle in haystack or needle.replace("\n", " ") in haystack.replace("\n", " "):
        return True
    # Codex hard-wraps messages at terminal boundaries and inserts indentation
    # on continuation lines. This affects both the staged one-line pointer and
    # short direct briefs that contain intentional newlines. Permit whitespace
    # inserted by that layout, but retain every whitespace boundary present in
    # the source prompt. The latter keeps a deleted source space from becoming
    # a false submission match.
    layout_pattern = "".join(
        r"\s+" if character.isspace() else rf"{re.escape(character)}\s*"
        for character in needle
    )
    return re.search(layout_pattern, haystack) is not None


def _last_codex_input_start(lines: list[str]) -> int | None:
    for index in range(len(lines) - 1, -1, -1):
        if _codex_input_line(lines[index]):
            return index
    return None


def _codex_non_draft_line_after_input(line: str) -> bool:
    stripped = line.strip()
    if stripped.startswith(("╭", "╰", "│")):
        return False
    # Codex renders a submitted-but-not-yet-consumed prompt in its native
    # queue.  The queue header and its ``↳`` body are input state, not an
    # assistant reply marker.  Likewise, the composer footer describes the
    # editable draft and must never turn an unsubmitted paste into proof.
    if _CODEX_NATIVE_QUEUE_HEADER_RE.match(stripped) or stripped.startswith("↳"):
        return False
    if stripped.lower().startswith(("tab to queue message", "shift+tab to queue message")):
        return False
    # Any "• "-prefixed line is a codex assistant/tool marker (incl. a plain
    # text reply like "• Ack.").  A bare divider is persistent TUI chrome and
    # is intentionally not evidence: it can sit below an editable composer.
    if stripped.startswith("• "):
        return True
    return stripped.startswith("⎿")


_CODEX_NATIVE_QUEUE_HEADER_RE = re.compile(
    r"^(?:[•◦]\s*)?messages to be submitted after next tool call\b", re.IGNORECASE,
)


def _codex_native_queue_snapshot(pane_text: str) -> tuple[str, ...]:
    """Return the visible native queued-message region as stable markers."""
    lines = pane_text.splitlines()
    markers: list[str] = []
    in_queue = False
    for line in lines:
        stripped = line.strip()
        if _CODEX_NATIVE_QUEUE_HEADER_RE.match(stripped):
            in_queue = True
            markers.append(stripped)
            continue
        if not in_queue:
            continue
        if _codex_input_line(line):
            in_queue = False
            continue
        if stripped:
            markers.append(stripped)
    return tuple(markers)


def _codex_prompt_in_native_queue(pane_text: str, prompt: str) -> bool:
    """True when the exact prompt is in Codex's native queued region."""
    lines = pane_text.splitlines()
    for index, line in enumerate(lines):
        if not _CODEX_NATIVE_QUEUE_HEADER_RE.match(line.strip()):
            continue
        queued: list[str] = []
        for candidate in lines[index + 1:]:
            if _codex_input_line(candidate):
                break
            queued.append(candidate)
        if _codex_prompt_in_lines(queued, prompt):
            return True
    return False


_CODEX_PREVIEW_HEADER_RE = re.compile(
    r"^(?:[•◦]\s*)?(?:messages to be submitted (?:after next tool call|at end of turn)|queued follow-up inputs)\b",
    re.IGNORECASE,
)


def _codex_waiting_entries(pane_text: str) -> list[list[str]]:
    """The rows of each message in the queue preview right above the composer.

    Any other output below a preview makes it an old one."""
    lines = pane_text.splitlines()
    composer = _last_codex_input_start(lines)
    entries: list[list[str]] | None = None
    entry: list[str] | None = None
    for line in lines[:composer or 0]:
        stripped = line.strip()
        if _CODEX_PREVIEW_HEADER_RE.match(stripped):
            entries = entries or []
            entry = None
        elif entries is None or set(stripped) == {"─"}:
            continue
        elif not stripped:
            if entry is not None:
                entry.append("")  # An empty line of the message takes one of its rows.
        elif stripped.startswith("↳"):
            entry = [stripped.removeprefix("↳").strip()]
            entries.append(entry)
        elif not line.startswith("  "):
            entries = None
        elif stripped.endswith("edit last queued message"):
            entry = None
        elif entry is not None:
            entry.append(stripped)
    return entries or []


def _codex_entry_shows(rows: list[str], prompt: str) -> bool:
    """Whether Codex shows `prompt` as `rows`: all of it, or three rows and an ellipsis."""
    text = " ".join(prompt.split())
    while rows and not rows[-1]:
        rows = rows[:-1]

    def reach(shown: list[str]) -> int:
        at = 0
        for row in filter(None, shown):
            at += text[at:at + 1] == " "
            row = " ".join(row.split())
            if not text.startswith(row, at):
                return -1
            at += len(row)
        return at
    return bool(text) and (reach(rows) == len(text)
                           or (len(rows) == 4 and rows[3] == "…" and 0 < reach(rows[:3]) < len(text)))


def codex_prompt_newly_queued(before: str, after: str, prompt: str) -> bool:
    """True when Codex's queue shows one more message like `prompt` than before its paste.

    For the caption of that one send only. A cut preview is no proof of submission."""
    if _last_codex_input_start(before.splitlines()) is None:
        return False  # No readable screen before the paste: an older entry could pass for this one.
    was, now = (sum(_codex_entry_shows(rows, prompt) for rows in _codex_waiting_entries(pane))
                for pane in (before, after))
    return now > was


def codex_prompt_submitted(pane_text: str, prompt: str) -> bool:
    """True once `prompt` has been SUBMITTED to a codex TUI (in history, or a
    reply/tool marker follows it), not merely pasted into the bottom draft."""
    if "API Error:" in pane_text:
        return True
    lines = pane_text.splitlines()
    input_start = _last_codex_input_start(lines)
    history_lines = lines if input_start is None else lines[:input_start]
    if _codex_prompt_in_lines(history_lines, prompt):
        return True
    # A prompt can be submitted to Codex's native working-turn queue before
    # any assistant marker or model output exists.  This region is distinct
    # from the editable bottom composer and is the positive discriminator for
    # the corresponding synthetic shape.
    if _codex_prompt_in_native_queue(pane_text, prompt):
        return True
    if input_start is None:
        return False
    if not _codex_prompt_in_lines(lines[input_start:], prompt):
        return False
    return any(_codex_non_draft_line_after_input(line) for line in lines[input_start + 1:])


def _codex_composer_lines(lines: list[str], input_start: int) -> list[str]:
    """Limit draft matching to the editable composer, before native queue UI."""
    tail = lines[input_start:]
    for index, line in enumerate(tail):
        if _CODEX_NATIVE_QUEUE_HEADER_RE.match(line.strip()):
            return tail[:index]
    return tail


def _codex_collapsed_paste_matches_prompt(line: str, prompt: str) -> bool:
    match = re.search(r"\[Pasted Content (?P<count>\d+) chars\]", line)
    return match is not None and int(match.group("count")) == len(prompt)


def codex_prompt_in_active_draft(
    pane_text: str, prompt: str, *, exact: bool = False,
) -> bool:
    """True when `prompt` sits UNSUBMITTED in codex's bottom input draft
    (adapted from the public baseline: brief in the input-and-after region, no reply marker
    after it). A collapsed paste in the draft counts — the brief's text is
    hidden behind `[Pasted Content N chars]`, so a text match would miss it and
    wrongly read the unsubmitted draft as gone (symmetric with the claude
    branch; without it a collapsed codex brief false-confirms via the
    receipt's placeholder-not-in-draft tier)."""
    if codex_reset_interstitial_visible(pane_text):
        return False
    lines = pane_text.splitlines()
    input_start = _last_codex_input_start(lines)
    if input_start is None:
        return False
    composer_lines = _codex_composer_lines(lines, input_start)
    if exact:
        if any(_codex_collapsed_paste_matches_prompt(line, prompt) for line in composer_lines):
            return True
    elif any(re.search(r"\[Pasted Content \d+ chars\]", line) for line in composer_lines):
        return True
    if not _codex_prompt_in_lines(composer_lines, prompt):
        return False
    return not any(_codex_non_draft_line_after_input(line) for line in composer_lines[1:])




#: Submission proof (`spawn.ok` requires it for a real provider TUI) and its
#: negative (proof the brief is still an unsubmitted draft → re-paste once).
from cursor_receipts import receipt_key as cursor_receipt_key, receipts as cursor_receipts, high_water as cursor_high_water

def cursor_prompt_ready(pane_text: str) -> bool:
    lines = [line.strip() for line in pane_text.splitlines() if line.strip()]
    return bool(lines and lines[-1] == "›" and "! identity mismatch" not in pane_text)

def cursor_prompt_submitted(pane_text: str, prompt: str, baseline_n: int = 0) -> bool:
    return any(n > baseline_n and key == cursor_receipt_key(prompt) for n, key in cursor_receipts(pane_text))

def cursor_prompt_in_active_draft(pane_text: str, prompt: str) -> bool:
    composer = pane_text.rsplit("›", 1)[-1] if "›" in pane_text else ""
    return bool(cursor_receipt_key(prompt) and cursor_receipt_key(prompt) in " ".join(composer.split()))

READY_PREDICATES["cursor"] = cursor_prompt_ready

SUBMIT_PREDICATES = {
    "cursor": cursor_prompt_submitted,
    "claude": claude_prompt_submitted,
    "codex": codex_prompt_submitted,
    "gemini": gemini_prompt_submitted,
}

_CLAUDE_SUBMISSION_MARKERS = ("✻ ", "✶ ", "✳ ", "⏺ ", "⎿ ", "● ")




def _submission_marker_snapshot(pane_text: str, provider: str) -> tuple[str, ...]:
    lines = pane_text.splitlines()
    if provider == "cursor":
        return tuple(str(n) for n, _ in cursor_receipts(pane_text))
    if provider == "gemini":
        composer_index = _gemini_composer_index(lines)
        if composer_index is None:
            return tuple()
        return tuple(
            line.strip() for line in lines[:composer_index]
            if line.lstrip().startswith("> ")
        )
    if provider == "claude":
        input_start = _last_claude_input_start(lines)
        history = lines if input_start is None else lines[:input_start]
        return tuple(line.strip() for line in history if line.strip().startswith(_CLAUDE_SUBMISSION_MARKERS))
    if provider == "codex":
        return (
            tuple(line.strip() for line in lines if _codex_non_draft_line_after_input(line))
            + _codex_native_queue_snapshot(pane_text)
        )
    return ()


def submission_proven_after(pane_text: str, baseline: str, prompt: str, provider: str) -> bool:
    """Require new provider evidence after the exact pre-paste baseline."""
    if provider == "cursor":
        return cursor_prompt_submitted(pane_text, prompt, cursor_high_water(baseline))
    if provider == "gemini":
        if gemini_prompt_in_active_draft(pane_text, prompt):
            return False
        return len(_gemini_matching_echoes(pane_text, prompt)) > len(_gemini_matching_echoes(baseline, prompt))
    if "API Error:" in pane_text and "API Error:" not in baseline:
        return True
    # A stale history/body marker must not win over the current editable
    # composer.  This veto is deliberately checked before marker deltas so a
    # row-5985-shaped pane cannot false-confirm merely because the same text
    # appeared in an earlier turn.
    draft_predicate = DRAFT_PREDICATES.get(provider)
    if draft_predicate is not None and draft_predicate(pane_text, prompt):
        return False
    predicate = SUBMIT_PREDICATES.get(provider)
    if predicate is None or not predicate(pane_text, prompt):
        return False
    after_markers = _submission_marker_snapshot(pane_text, provider)
    baseline_markers = _submission_marker_snapshot(baseline, provider)
    if provider == "claude":
        return after_markers != baseline_markers
    return len(after_markers) > len(baseline_markers)
DRAFT_PREDICATES = {
    "cursor": cursor_prompt_in_active_draft,
    "claude": claude_prompt_in_active_draft,
    "codex": codex_prompt_in_active_draft,
    "gemini": gemini_prompt_in_active_draft,
}

# NOTE: there are deliberately NO pre-paste delivery-readiness predicates here.
# A short-lived pair (`claude_draft_occupied` / `pane_ready_for_delivery`) gated
# tell/send on the recipient's draft and turn state; claude renders a greyed
# placeholder suggestion ON its caret line at idle, `capture-pane` returns it as
# plain text, so the gate read every idle pane as draft-occupied and held every
# tell forever. Tells ALWAYS submit — the TUIs queue mid-turn input natively.
# The predicates above are submission EVIDENCE, gathered after the paste; they
# must never become a precondition for it.
