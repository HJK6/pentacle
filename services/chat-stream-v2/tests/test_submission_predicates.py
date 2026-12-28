"""Viewport predicates distinguish a submitted brief from one still sitting in
the input draft.

`*_submitted` must be True only once the brief has left the draft (into history,
or a reply marker follows it); `*_in_active_draft` must be True exactly when the
brief is on screen, unsubmitted, in the input box. A predicate that confirms a
draft must not confirm delivery, while a submitted brief must be recognized
even when the provider redraws its interface.
"""

from __future__ import annotations
from pathlib import Path

import pytest

from boot_ready import (  # noqa: E402
    claude_composer_empty,
    claude_prompt_ready,
    claude_prompt_in_active_draft,
    claude_prompt_submitted,
    claude_tui_readiness,
    codex_prompt_in_active_draft,
    codex_prompt_newly_queued,
    codex_prompt_submitted,
    submission_proven_after,
)

BRIEF = "run the delivery check now"

# -- claude --------------------------------------------------------------------
CLAUDE_DRAFT = "⏵⏵ bypass permissions on (bypass)\n❯ run the delivery check now"
CLAUDE_SUBMITTED_HISTORY = "⏺ run the delivery check now\n\n✻ Working…\n❯ "
CLAUDE_SUBMITTED_MARKER = "❯ run the delivery check now\n⎿  reading the repo\n❯ "
CLAUDE_BOOT = "⏵⏵ bypass permissions on (bypass)\n❯ "
CLAUDE_MANAGED_BOOT = """Claude Code v2.1.286
Bypass permissions mode was disabled by settings
────────────────────────────────
❯
────────────────────────────────
⏸ manual mode on · ? for shortcuts
"""


def test_claude_unsubmitted_draft_is_not_submitted() -> None:
    assert claude_prompt_submitted(CLAUDE_DRAFT, BRIEF) is False
    assert claude_prompt_in_active_draft(CLAUDE_DRAFT, BRIEF) is True


def test_claude_submitted_to_history_is_submitted() -> None:
    assert claude_prompt_submitted(CLAUDE_SUBMITTED_HISTORY, BRIEF) is True
    assert claude_prompt_in_active_draft(CLAUDE_SUBMITTED_HISTORY, BRIEF) is False


def test_claude_reply_marker_after_input_is_submitted() -> None:
    # Still echoed at the caret, but a reply marker follows it -> submitted.
    assert claude_prompt_submitted(CLAUDE_SUBMITTED_MARKER, BRIEF) is True
    assert claude_prompt_in_active_draft(CLAUDE_SUBMITTED_MARKER, BRIEF) is False


def test_claude_empty_boot_is_neither() -> None:
    assert claude_prompt_submitted(CLAUDE_BOOT, BRIEF) is False
    assert claude_prompt_in_active_draft(CLAUDE_BOOT, BRIEF) is False


def test_managed_claude_manual_mode_is_ready_with_an_empty_composer() -> None:
    assert claude_prompt_ready(CLAUDE_MANAGED_BOOT) is True
    assert claude_composer_empty(CLAUDE_MANAGED_BOOT) is True


def test_managed_claude_trust_dialog_is_not_ready() -> None:
    pane = "Claude Code\nQuick safety check: Is this a project you trust?\n❯ No, exit"
    assert claude_prompt_ready(pane) is False


def test_claude_historical_trust_dialog_leaves_current_composer_ready() -> None:
    pane = (
        "Quick safety check: Is this a project you trust?\n"
        "❯ 1. Yes, I trust this folder\n  2. No, exit\n\n"
        + CLAUDE_MANAGED_BOOT
    )
    assert claude_tui_readiness(pane) == "ready"
    assert claude_prompt_ready(pane) is True


def test_claude_login_screen_is_not_a_folder_trust_prompt() -> None:
    pane = "Quick safety check\n❯ 1. Yes, I trust this folder\nSign in to continue\n"
    assert claude_tui_readiness(pane) == "not_ready"


# -- codex ---------------------------------------------------------------------
# Fresh-codex layout: chrome + a separator ABOVE the composer, the `gpt-…` footer
# BELOW it (no reply marker). The below-composer footer must not read as a
# reply, else an unsubmitted draft false-confirms.
CODEX_DRAFT = "OpenAI Codex\n─────────\n› run the delivery check now\n  gpt-5-codex high"
CODEX_DRAFT_WITH_FOOTER_DIVIDER = (
    "OpenAI Codex\n─────────\n› run the delivery check now\n"
    "────────────────\n  gpt-5-codex high"
)
CODEX_SUBMITTED = "› run the delivery check now\n• Working (esc to interrupt)\n─────────\n› "
CODEX_BOOT = "OpenAI Codex\n─────────\n› \n  gpt-5-codex high"


def test_codex_unsubmitted_draft_is_not_submitted() -> None:
    assert codex_prompt_submitted(CODEX_DRAFT, BRIEF) is False
    assert codex_prompt_in_active_draft(CODEX_DRAFT, BRIEF) is True


def test_codex_footer_divider_is_not_submission_proof() -> None:
    assert codex_prompt_submitted(CODEX_DRAFT_WITH_FOOTER_DIVIDER, BRIEF) is False
    assert codex_prompt_in_active_draft(CODEX_DRAFT_WITH_FOOTER_DIVIDER, BRIEF) is True


def test_codex_submitted_with_reply_marker_is_submitted() -> None:
    # The brief moved into history above the new composer caret -> submitted.
    assert codex_prompt_submitted(CODEX_SUBMITTED, BRIEF) is True
    assert codex_prompt_in_active_draft(CODEX_SUBMITTED, BRIEF) is False


def test_codex_prompt_submitted_tolerates_terminal_wrap_in_staged_pointer() -> None:
    """hostb Codex wraps the staged pointer at a hyphen and adds indent."""
    pointer = (
        "Read /tmp/public-test/example-pointer.txt "
        "and follow the complete prompt exactly."
    )
    pane = "\n".join(
        [
            "OpenAI Codex",
            "› Read /tmp/public-test/example-",
            "  pointer.txt and",
            "  follow the complete prompt exactly.",
            "• I’ll read the specified prompt and carry it out.",
            "› Use /skills to list available skills",
        ]
    )

    assert codex_prompt_submitted(pane, pointer) is True


def test_codex_prompt_submitted_rejects_deleted_pointer_whitespace() -> None:
    pointer = (
        "Read /tmp/public-test/example-pointer.txt "
        "and follow the complete prompt exactly."
    )
    pane = "\n".join(
        [
            "OpenAI Codex",
            "› Read /tmp/public-test",
            "  example-pointer.txtand",
            "  follow the complete prompt exactly.",
            "• I’ll read the specified prompt and carry it out.",
            "› Use /skills to list available skills",
        ]
    )

    assert codex_prompt_submitted(pane, pointer) is False


DIRECT_PROMPT = """Synthetic multiline delivery check. Immediately run:
public-cli complete --id 0 --status done --result '{"summary":"synthetic prompt readback ok","findings":[],"next_action":"readback_complete"}' --close
"""


def test_codex_direct_multiline_brief_tolerates_hyphen_wrap() -> None:
    """A direct peer-host specimen wrapped after ``prompt-``."""
    pane = "\n".join(
        [
            "OpenAI Codex",
            "› Synthetic multiline delivery check. Immediately run:",
            '  public-cli complete --id 0 --status done --result \'{"summary":"synthetic prompt',
            '  readback ok","findings":[],"next_action":"readback_complete"}\' --close',
            "• I will run the requested report.",
            "› ",
        ]
    )

    assert codex_prompt_submitted(pane, DIRECT_PROMPT) is True
    assert codex_prompt_in_active_draft(pane, DIRECT_PROMPT) is False


def test_codex_empty_boot_is_neither() -> None:
    assert codex_prompt_submitted(CODEX_BOOT, BRIEF) is False
    assert codex_prompt_in_active_draft(CODEX_BOOT, BRIEF) is False


# A ~2100-char codex brief collapses to `[Pasted Content N chars]`; its text is
# NOT on screen, so the draft predicate must recognise the placeholder itself —
# else an Enter-lost collapsed draft reads as gone and the receipt's
# placeholder-not-in-draft tier false-confirms an idle pane (Invariant A).
CODEX_COLLAPSED_DRAFT = "OpenAI Codex\n─────────\n› [Pasted Content 2148 chars]\n  gpt-5-codex high"
CODEX_COLLAPSED_SUBMITTED = "› [Pasted Content 2148 chars]\n• Working (esc to interrupt)\n─────────\n› "

# Synthetic evidence: the first receipt is recorded while the complete body is
# still editable, then one Enter-only press moves it into the queued region.
SAMPLE_BODY = "read the current scope and report it"
SAMPLE_EDITABLE = (
    "OpenAI Codex\n"
    "─────────\n"
    "› read the current scope and report it\n"
    "tab to queue message"
)
SAMPLE_QUEUED = (
    "OpenAI Codex\n"
    "Messages to be submitted after next tool call (press esc to interrupt and send immediately)\n"
    "↳ read the current scope and report it\n"
    "• scope readback: services/chat-stream-v2\n"
    "› "
)


def test_codex_collapsed_unsubmitted_draft_is_in_active_draft() -> None:
    assert codex_prompt_in_active_draft(CODEX_COLLAPSED_DRAFT, BRIEF) is True
    assert codex_prompt_submitted(CODEX_COLLAPSED_DRAFT, BRIEF) is False


def test_codex_collapsed_submitted_left_the_draft() -> None:
    # Placeholder moved above the new composer caret -> not in the active draft.
    assert codex_prompt_in_active_draft(CODEX_COLLAPSED_SUBMITTED, BRIEF) is False


def test_sample_editable_receipt_is_false_and_enter_readback_is_true() -> None:
    assert codex_prompt_submitted(SAMPLE_EDITABLE, SAMPLE_BODY) is False
    assert codex_prompt_in_active_draft(SAMPLE_EDITABLE, SAMPLE_BODY, exact=True) is True
    assert codex_prompt_submitted(SAMPLE_QUEUED, SAMPLE_BODY) is True
    assert codex_prompt_in_active_draft(SAMPLE_QUEUED, SAMPLE_BODY, exact=True) is False


def test_codex_stale_history_is_vetoed_by_current_active_composer() -> None:
    baseline = "OpenAI Codex\n─────────\n› "
    pane = "› run the delivery check now\n• old reply\n› run the delivery check now\n"
    assert codex_prompt_submitted(pane, BRIEF) is True  # history alone is ambiguous
    assert submission_proven_after(pane, baseline, BRIEF, "codex") is False


# -- Claude native queue (spec_pentacle__chat_queued_message_state_2026_10) ----
from boot_ready import claude_prompt_in_native_queue  # noqa: E402

CLAUDE_LIVE_QUEUED = (
    "● Bash(python3 -c 'import time; time.sleep(300)')\n"
    "  ⎿  Running… (2m 26s · timeout 10m)\n"
    "❯ run the delivery check now\n"
    "  ctrl+x ctrl+s to send now\n"
    "· Computing… (2m 29s · ↓ 89 tokens)\n"
    "─────────\n"
    "❯ Press up to edit queued messages\n"
    "─────────\n"
)
CLAUDE_TWO_QUEUED = (
    "✻ Computing… (10s)\n"
    "❯ an earlier queued message\n"
    "❯ run the delivery check now that wraps onto\n"
    "  a second line\n"
    "  ctrl+x ctrl+s to send now\n"
    "─────────\n"
    "❯ \n"
)


def test_claude_live_queue_shape_is_queued_and_also_submitted() -> None:
    # The queued prompt sits above the composer, which the submit predicate
    # (correctly, for delivery) accepts; the queue predicate tells them apart.
    assert claude_prompt_submitted(CLAUDE_LIVE_QUEUED, BRIEF) is True
    assert claude_prompt_in_native_queue(CLAUDE_LIVE_QUEUED, BRIEF) is True


def test_claude_stacked_and_wrapped_queue_entries_match() -> None:
    assert claude_prompt_in_native_queue(CLAUDE_TWO_QUEUED, BRIEF + " that wraps onto a second line") is True
    assert claude_prompt_in_native_queue(CLAUDE_TWO_QUEUED, "an earlier queued message") is True


def test_claude_submitted_history_draft_and_boot_are_not_queued() -> None:
    assert claude_prompt_in_native_queue(CLAUDE_SUBMITTED_HISTORY, BRIEF) is False
    assert claude_prompt_in_native_queue(CLAUDE_SUBMITTED_MARKER, BRIEF) is False
    assert claude_prompt_in_native_queue(CLAUDE_DRAFT, BRIEF) is False
    assert claude_prompt_in_native_queue(CLAUDE_BOOT, BRIEF) is False
    # A different message is queued: this prompt is not.
    assert claude_prompt_in_native_queue(CLAUDE_LIVE_QUEUED, "something else entirely") is False


# Codex 0.159.0, captured live on a macOS peer 2026-10-05 (busy_seat_send_probe pane):
# the queue header gained a "• " bullet and wraps at the pane width.
from boot_ready import prompt_in_native_queue  # noqa: E402

CODEX_159_QUEUED = (
    "› You are a disposable test target.\n"
    "• Working (23s • esc to interrupt) · 1 background terminal running · /ps to vie…\n"
    "• Messages to be submitted after next tool call (press esc to interrupt and send\n"
    "  immediately)\n"
    "  ↳ [from hostb:v2-0000aaaa] [send:send-b71b9a74-64f5-402d-bf9f-\n"
    "    0d0ebf32a897]\n"
    "    probe busyprobe-f376b075d6 while busy\n"
    "› Ask Codex to do anything\n"
    "  GPT-6-Luna low · ~/agent-workspace · Run foregroun…  ⚠ 1 warning · f2 to view\n"
)


def test_codex_159_bulleted_queue_header_is_native_queue() -> None:
    assert prompt_in_native_queue(CODEX_159_QUEUED, "probe busyprobe-f376b075d6 while busy", "codex") is True
    assert prompt_in_native_queue(CODEX_159_QUEUED, "some other message", "codex") is False
    # The pre-0.159 unbulleted shape still matches.
    assert prompt_in_native_queue(SAMPLE_QUEUED, SAMPLE_BODY, "codex") is True


# Codex 0.177.3 (pending_input_preview.rs): each waiting message shows at most three
# lines, then an ellipsis, under one of three headers.
CODEX_LONG = ("Please hand this work to somebody else so that you can look into the open questions first. "
              "I do not want to split your attention. If the work is almost done, finish it first and then "
              "we can talk about the open questions and the other two things from yesterday")


CODEX_CUT = ("  ↳ Please hand this work to somebody else so that you can look into the open\n"
             "    questions first. I do not want to split your attention. If the work is\n"
             "    almost done, finish it first and then we can talk about the open questions\n"
             "    …\n")
CODEX_HEADERS = [
    "• Messages to be submitted after next tool call (press esc to interrupt and send\n  immediately)\n",
    "• Messages to be submitted at end of turn\n",
    "• Queued follow-up inputs\n",
]


def _codex_pane(preview="", below=""):
    return f"◦ Working (4s • esc to interrupt)\n\n{preview}{below}\n› Ask Codex to do anything\n\n  GPT-6-Luna low\n"


@pytest.mark.parametrize("header", CODEX_HEADERS)
def test_codex_shows_one_more_cut_message_than_before_the_paste(header) -> None:
    other = "  ↳ [from hostb:v2-0000aaaa] another message waits here too\n"
    now = _codex_pane(header + other + CODEX_CUT)
    assert codex_prompt_newly_queued(_codex_pane(), now, CODEX_LONG) is True
    assert codex_prompt_newly_queued(_codex_pane(header + other), now, CODEX_LONG) is True
    assert codex_prompt_newly_queued(now, _codex_pane(header + other + CODEX_CUT + CODEX_CUT), CODEX_LONG) is True
    hint = "    ⇧ + ← edit last queued message\n"
    assert codex_prompt_newly_queued(_codex_pane(), _codex_pane(header + CODEX_CUT + hint), CODEX_LONG) is True
    assert codex_prompt_newly_queued(_codex_pane(), _codex_pane(header + "  ↳ short one\n" + hint), "short one") is True
    gaps = header + "  ↳ First part.\n\n    Second part.\n    …\n"
    assert codex_prompt_newly_queued(_codex_pane(), _codex_pane(gaps), "First part.\n\nSecond part.\n\nThird part.") is True
    # The landing proof and the account cap ask for the whole text, as before.
    assert codex_prompt_submitted(now, CODEX_LONG) is False
    assert prompt_in_native_queue(now, CODEX_LONG, "codex") is False


@pytest.mark.parametrize("before, after, prompt", [
    # An older entry with the same beginning, and a screen that never changed.
    (_codex_pane(CODEX_HEADERS[2] + CODEX_CUT), _codex_pane(CODEX_HEADERS[2] + CODEX_CUT), CODEX_LONG[:-12] + " another end"),
    # The same entry in another section now.
    (_codex_pane(CODEX_HEADERS[0] + CODEX_CUT), _codex_pane(CODEX_HEADERS[1] + CODEX_CUT), CODEX_LONG),
    # An old preview further up, below it an input and its reply.
    (_codex_pane(), _codex_pane(CODEX_HEADERS[2] + CODEX_CUT, "› an older input\n• Its reply.\n"), CODEX_LONG),
    (_codex_pane(), _codex_pane(CODEX_HEADERS[2] + CODEX_CUT, "• Its reply.\n"), CODEX_LONG),
    (_codex_pane(), _codex_pane(CODEX_HEADERS[2] + CODEX_CUT + "    ⇧← edit last queued message\n", "• Its reply.\n"), CODEX_LONG),
    # No readable screen before the paste.
    ("", _codex_pane(CODEX_HEADERS[2] + CODEX_CUT), CODEX_LONG),
    # A longer entry, a joined word, another word, a message that is not cut, and one cut too early.
    (_codex_pane(), _codex_pane(CODEX_HEADERS[2] + "  ↳ operator order\n    for someone else\n"), "operator order"),
    (_codex_pane(), _codex_pane(CODEX_HEADERS[2] + CODEX_CUT.replace("this work", "thiswork")), CODEX_LONG),
    (_codex_pane(), _codex_pane(CODEX_HEADERS[2] + CODEX_CUT), CODEX_LONG.replace("somebody", "nobody")),
    (_codex_pane(), _codex_pane(CODEX_HEADERS[2] + CODEX_CUT.replace("    …\n", "")), CODEX_LONG),
    (_codex_pane(), _codex_pane(CODEX_HEADERS[2] + "  ↳ Please hand this work\n    …\n"), CODEX_LONG),
    (_codex_pane(), _codex_pane(CODEX_HEADERS[2] + CODEX_CUT), ""),
], ids=["same-beginning", "moved", "old-section", "old-section-reply", "old-section-hint", "no-screen", "longer", "joined-word", "other-word",
        "not-cut", "cut-early", "empty"])
def test_codex_queue_preview_of_another_message_does_not_count(before, after, prompt) -> None:
    assert codex_prompt_newly_queued(before, after, prompt) is False


# -- gemini --------------------------------------------------------------------
# Real `tmux capture-pane` snapshots of a live detached gemini-cli pane
# (fixtures/gemini_*_pane.txt): a gemini-cli chrome change fails loudly here
# instead of silently un-proving spawns.
from boot_ready import (  # noqa: E402
    DRAFT_PREDICATES,
    READY_PREDICATES,
    SUBMIT_PREDICATES,
    gemini_prompt_in_active_draft,
    gemini_prompt_ready,
    gemini_prompt_submitted,
)

GEMINI_PROMPT = "PREDICATE_TEST_ONE"


def _gemini_pane(name: str) -> str:
    return (Path(__file__).resolve().parent / "fixtures" / name).read_text(encoding="utf-8")


def test_gemini_unsubmitted_draft_is_not_submitted() -> None:
    pane = _gemini_pane("gemini_draft_pane.txt")
    assert gemini_prompt_submitted(pane, GEMINI_PROMPT) is False
    assert gemini_prompt_in_active_draft(pane, GEMINI_PROMPT) is True


def test_gemini_submitted_prompt_is_submitted() -> None:
    pane = _gemini_pane("gemini_submitted_pane.txt")
    assert gemini_prompt_submitted(pane, GEMINI_PROMPT) is True
    assert gemini_prompt_in_active_draft(pane, GEMINI_PROMPT) is False


def test_gemini_idle_pane_is_ready_and_proves_nothing() -> None:
    pane = _gemini_pane("gemini_idle_pane.txt")
    assert gemini_prompt_ready(pane) is True
    assert gemini_prompt_submitted(pane, GEMINI_PROMPT) is False
    assert gemini_prompt_in_active_draft(pane, GEMINI_PROMPT) is False


def test_gemini_baseline_draft_is_vetoed_by_marker_delta() -> None:
    """The unsubmitted draft contains the prompt; only NEW evidence after the
    baseline proves submission (mirrors the codex stale-history veto)."""
    baseline = _gemini_pane("gemini_idle_pane.txt")
    draft = _gemini_pane("gemini_draft_pane.txt")
    assert submission_proven_after(draft, baseline, GEMINI_PROMPT, "gemini") is False
    assert submission_proven_after(
        _gemini_pane("gemini_submitted_pane.txt"), draft, GEMINI_PROMPT, "gemini") is True


def test_gemini_is_wired_into_the_dispatch_tables() -> None:
    assert READY_PREDICATES["gemini"] is gemini_prompt_ready
    assert SUBMIT_PREDICATES["gemini"] is gemini_prompt_submitted
    assert DRAFT_PREDICATES["gemini"] is gemini_prompt_in_active_draft

# Captured from the real Pentacle REPL in an owned tmux pane with a fake agent.
def test_cursor_recorded_pane_states_and_counter_proof():
    from boot_ready import cursor_prompt_ready, cursor_prompt_in_active_draft
    root = Path(__file__).parent / 'fixtures'
    pane = lambda state: (root / f'cursor_{state}_pane.txt').read_text()
    prompt = 'run the delivery check now'
    assert cursor_prompt_ready(pane('idle'))
    assert cursor_prompt_in_active_draft(pane('draft'), prompt)
    assert not submission_proven_after(pane('draft'), pane('idle'), prompt, 'cursor')
    assert submission_proven_after(pane('submitted'), pane('idle'), prompt, 'cursor')
    assert submission_proven_after(pane('queued'), pane('submitted'), 'queued-prompt', 'cursor')
    assert not cursor_prompt_ready(pane('mismatch'))
