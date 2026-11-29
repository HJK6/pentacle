"""A14b Step 2 observes the positive-composer rule and changes no input."""

import hashlib
import json
import re

import pytest

import boot_ready
import comms as comms_module
import tmux_transport
from boot_ready import composer_redacted_tail, composer_shape, positive_composer_decision
from comms import Comms
from sessions import VerbError
from test_codex_reset_consumption_guard import RESET_INTERSTITIAL
from test_provider_prompt_guard import (
    APPROVALS, BODY, CLAUDE_COMPOSER, CODE, HOST, NAME, TARGET, TRUST, RecordingTmux,
    codex_submitted_screen, delivery, frame, immediate_transport_ticks, message, numbered_draft,
)

assert immediate_transport_ticks  # autouse fixture shared with the Step 1 suite

DIVIDER = "─" * 48
BYPASS = "  ⏵⏵ bypass permissions on (shift+tab to cycle)"
CLAUDE_IDLE = f"✻ Baked for 1s · done 1:32 PM\n{DIVIDER}\n❯ \n{DIVIDER}\n{BYPASS}"
CLAUDE_MANUAL = (f"{DIVIDER}\n❯ \n{DIVIDER}\n"
                 "  ⏸ manual mode on · ? for shortcuts                       ◐ medium · /effort")
CLAUDE_OCCUPIED = f"{DIVIDER}\n❯ An operator draft\n  on two rows\n{DIVIDER}\n{BYPASS}"
CLAUDE_WORKING = (f"✶ Ideating… (2s · ↓ 70 tokens)\n  ⎿  Tip: Run /help\n{DIVIDER}\n❯ \n{DIVIDER}\n"
                  f"{BYPASS} · esc to interrupt")
CLAUDE_QUEUED = (f"❯ A queued message\n  ctrl+x ctrl+s to send now\n✽ Ideating… (2s · ↓ 82 tokens)\n"
                 f"{DIVIDER}\n❯ Press up to edit queued messages\n{DIVIDER}\n{BYPASS} · esc to interrupt")
CODEX_IDLE = "› Ask Codex to do anything\n  GPT-6.2-Sol low · ~/work · Creat…  ⚠ 1 warning · f2 to view"
CODEX_WORKING = ("◦ Working (28s • esc to interrupt)\n› Ask Codex to do anything\n"
                 "  GPT-6-Luna max · ~/agent-work…  ⚠ 1 warning · f2 to view")
LOGGER = "chat_streamd_v2.tmux_transport"


def lines(caplog):
    return [json.loads(record.removeprefix("a14b_input "))
            for record in caplog.messages if record.startswith("a14b_input ")]


def hashed(attempt_id):
    return hashlib.sha256(attempt_id.encode()).hexdigest()[:16]


@pytest.mark.parametrize(("provider", "pane"), [
    pytest.param("claude", CLAUDE_IDLE, id="claude-idle-bypass"),
    pytest.param("claude", CLAUDE_MANUAL, id="claude-idle-manual"),
    pytest.param("claude", CLAUDE_OCCUPIED, id="claude-occupied"),
    pytest.param("claude", CLAUDE_WORKING, id="claude-working"),
    pytest.param("claude", CLAUDE_QUEUED, id="claude-native-queue"),
    pytest.param("claude", numbered_draft("claude", "1. Existing draft"), id="claude-numbered-draft"),
    pytest.param("claude", f"{frame('claude_bash')}\n{CLAUDE_IDLE}", id="claude-stale-picker"),
    pytest.param("claude", f"{CLAUDE_IDLE}\n  ✔ Update installed · Restart to apply", id="claude-update"),
    pytest.param("codex", CODEX_IDLE, id="codex-idle"),
    pytest.param("codex", CODEX_WORKING, id="codex-working"),
    pytest.param("codex", numbered_draft("codex", "1. Existing draft"), id="codex-numbered-draft"),
    pytest.param("codex", "› A wrapped operator draft\n  continues here\n  gpt-6.2-sol high", id="codex-wrapped"),
])
def test_positive_composer_allows(provider, pane):
    assert positive_composer_decision(pane, provider) == "allow"


@pytest.mark.parametrize(("provider", "pane", "decision"), [
    *[pytest.param(p, frame(f), "prompt_waiting", id=f"picker-{f}") for p, f in
      [param.values for param in APPROVALS]],
    pytest.param("codex", frame("codex_elided_header"), "prompt_waiting", id="codex-elided-heading"),
    pytest.param("codex", TRUST, "not_ready", id="trust"),
    pytest.param("codex", RESET_INTERSTITIAL, "not_ready", id="reset"),
    pytest.param("claude", "", "not_ready", id="unreadable-capture"),
    pytest.param("claude", "❯ ", "not_ready", id="caret-alone"),
    pytest.param("claude", CLAUDE_COMPOSER, "not_ready", id="claude-without-box"),
    pytest.param("claude", f"{CLAUDE_IDLE}\nA later output row", "not_ready", id="composer-in-scrollback"),
    pytest.param("claude", f"{DIVIDER}\n❯ \n{DIVIDER}\n  an unknown footer", "not_ready", id="unknown-footer"),
    pytest.param("codex", "› Ask Codex to do anything\nunindented row\n  gpt-6.2-sol high", "not_ready",
                 id="codex-unknown-row"),
    pytest.param("gemini", CLAUDE_IDLE, "not_ready", id="unsupported-provider"),
    pytest.param("codex", CLAUDE_IDLE, "not_ready", id="other-provider-composer"),
])
def test_negative_frames_are_not_allowed(provider, pane, decision):
    assert positive_composer_decision(pane, provider) == decision


def test_shape_tokens_ignore_private_content():
    first = numbered_draft("claude", "private words one")
    second = numbered_draft("claude", "entirely different private text")
    assert composer_shape(first) == composer_shape(second) == ("divider", "caret", "divider", "footer_idle")
    assert composer_shape("") == ("unavailable",)
    assert composer_shape(CLAUDE_QUEUED)[:3] == ("caret", "queue", "working")


def test_redacted_tail_keeps_only_tokens_and_chrome_glyphs():
    pane = f"{DIVIDER}\n❯ secret 42 draft\n{DIVIDER}\n  a secret footer · token 99"
    tail = composer_redacted_tail(pane)
    assert tail == ["caret:❯_", "divider:─*", "other:_"]
    assert all(re.fullmatch(r"[a-z_]+:[^A-Za-z0-9]*", row) for row in tail)


@pytest.mark.parametrize("draft", [
    pytest.param("✓✗✓✓✗✗✓✗", id="glyph-only"),
    pytest.param("a·b·c • d ✔✔ ✗✗✗✗ ↓", id="glyph-runs"),
    pytest.param("✔️ ⚠️ ✳️", id="emoji-vs16"),
    pytest.param("❯✓✗ ✓", id="caret-led"),
    pytest.param("✓ done… (", id="working-shaped"),
])
def test_redacted_tail_keeps_no_glyph_from_a_draft(draft):
    # Draft rows alone (unknown layout), and a Claude box missing its footer.
    for pane in (f"{draft}\n  {draft}\n{draft}", f"{DIVIDER}\n❯ {draft}\n  {draft}\n{DIVIDER}"):
        assert positive_composer_decision(pane, "claude") == "not_ready"
        tail = composer_redacted_tail(pane)
        # Only the caret and the divider, which the frame itself supplies, survive.
        assert {glyph for row in tail for glyph in row.split(":", 1)[1]} <= {"❯", "─", "*", "_"}
        assert tail[-1] in ("other:_", "caret:❯_", "working:_", "divider:─*")


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "pane", "decision", "boundary"), [
    pytest.param("claude", CLAUDE_IDLE, "allow", "before_enter", id="claude-idle"),
    pytest.param("claude", CLAUDE_WORKING, "allow", "before_enter", id="claude-working"),
    pytest.param("codex", CODEX_IDLE, "allow", "before_enter", id="codex-idle"),
    pytest.param("codex", CODEX_WORKING, "allow", "before_enter", id="codex-working"),
    # The pre-paste frame is the first boundary the positive rule would refuse.
    pytest.param("claude", CLAUDE_COMPOSER, "not_ready", "before_paste", id="claude-unknown-layout"),
])
async def test_tell_emits_one_line_and_still_lands(provider, pane, decision, boundary, caplog):
    caplog.set_level("INFO", logger=LOGGER)
    tmux = RecordingTmux(screen=pane, submitted_screen=codex_submitted_screen if provider == "codex" else None)
    async with delivery(tmux, provider) as (_, comms, _):
        result = await comms.tell(message(tell_id="a14b-tell"))
    assert result["delivery_status"] == "delivered"
    assert tmux.actions == ["paste", "Enter"]
    [line] = lines(caplog)
    assert line == {
        "provider": provider, "path": "tell", "boundary": boundary, "baseline": "allow",
        "decision": decision, "attempt_hash": hashed("a14b-tell"), "shape_hash": line["shape_hash"],
        **({"tail_shape": line["tail_shape"]} if decision != "allow" else {}),
    }
    assert re.fullmatch(r"[0-9a-f]{16}", line["shape_hash"])


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("draft", ["1. Existing draft", "An unfinished operator note"])
async def test_typed_draft_never_withholds(provider, draft, caplog):
    caplog.set_level("INFO", logger=LOGGER)
    tmux = RecordingTmux(screen=numbered_draft(provider, draft),
                         submitted_screen=codex_submitted_screen if provider == "codex" else None)
    async with delivery(tmux, provider) as (_, comms, _):
        result = await comms.tell(message(tell_id=f"draft-{provider}"))
    assert result["delivery_status"] == "delivered"
    assert tmux.actions == ["paste", "Enter"]
    [line] = lines(caplog)
    assert (line["baseline"], line["decision"]) == ("allow", "allow")
    assert draft not in caplog.text and BODY not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "fixture"), APPROVALS)
async def test_picker_before_paste_emits_its_own_refusal_line(provider, fixture, caplog):
    caplog.set_level("INFO", logger=LOGGER)
    tmux = RecordingTmux(screen=frame(fixture))
    async with delivery(tmux, provider) as (_, comms, _):
        with pytest.raises(VerbError) as error:
            await comms.tell(message(tell_id="a14b-picker"))
    assert (error.value.code, error.value.extra["phase"], tmux.actions) == (CODE, "not_started", [])
    [line] = lines(caplog)
    assert (line["boundary"], line["baseline"], line["decision"]) == ("before_paste", "refuse", "prompt_waiting")
    assert line["attempt_hash"] == hashed("a14b-picker") and len(line["tail_shape"]) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("before", "boundary", "decision"), [
    pytest.param(CLAUDE_IDLE, "before_enter", "prompt_waiting", id="composer-then-picker"),
    pytest.param("READY", "before_paste", "not_ready", id="first-refusing-boundary-kept"),
])
async def test_picker_after_paste_emits_one_line(before, boundary, decision, caplog):
    caplog.set_level("INFO", logger=LOGGER)
    tmux = RecordingTmux(screen=before, after_paste=frame("claude_bash"))
    async with delivery(tmux, "claude") as (_, comms, _):
        result = await comms.tell(message())
    assert result["submission_confirmed"] is False and tmux.actions == ["paste"]
    [line] = lines(caplog)
    assert (line["boundary"], line["baseline"], line["decision"]) == (boundary, "refuse", decision)


@pytest.mark.asyncio
async def test_enter_retry_emits_a_separate_line(monkeypatch, caplog):
    caplog.set_level("INFO", logger=LOGGER)
    draft = numbered_draft("codex", BODY)
    tmux = RecordingTmux(screen=CODEX_IDLE)

    async def proof_on_retry(*args, **kwargs):
        if tmux.actions.count("Enter") == 2:
            return True
        tmux.screen = draft
        return False

    async with delivery(tmux, "codex") as (_, comms, _):
        monkeypatch.setattr(comms, "_submission_evidence", proof_on_retry)
        result = await comms.tell(message(tell_id="a14b-retry"))
    assert result["submission_confirmed"] is True
    assert tmux.actions == ["paste", "Enter", "Enter"]
    first, retry = lines(caplog)
    assert (first["boundary"], first["baseline"]) == ("before_enter", "allow")
    assert (retry["boundary"], retry["baseline"], retry["decision"]) == ("retry_enter", "allow", "allow")
    assert first["attempt_hash"] == retry["attempt_hash"] == hashed("a14b-retry")


@pytest.mark.asyncio
async def test_send_retry_refusal_emits_its_line(monkeypatch, caplog):
    caplog.set_level("INFO", logger=LOGGER)
    tmux = RecordingTmux(screen=CLAUDE_IDLE)

    async def prompt_during_proof(*args, **kwargs):
        tmux.screen = frame("claude_bash")
        return False

    monkeypatch.setattr(Comms, "_submission_evidence", prompt_during_proof)
    async with delivery(tmux, "claude") as (_, comms, _):
        await comms.send(message(request_id="a14b-send"))
    assert tmux.actions == ["paste", "Enter"]
    first, retry = lines(caplog)
    assert (first["path"], first["boundary"], first["baseline"]) == ("chat_send", "before_enter", "allow")
    assert (retry["boundary"], retry["baseline"], retry["decision"]) == ("retry_enter", "refuse", "prompt_waiting")
    assert first["attempt_hash"] == retry["attempt_hash"] == hashed("a14b-send")


@pytest.mark.asyncio
async def test_compact_and_spawn_paths_emit_their_lines(monkeypatch, caplog):
    from submission_events import EventProof

    caplog.set_level("INFO", logger=LOGGER)
    tmux = RecordingTmux(screen=CLAUDE_IDLE)
    async with delivery(tmux, "claude") as (store, comms, _):
        current = await store.fetch_session(HOST, NAME)
        await store.update_session(HOST, NAME, context_level="compact")
        comms.sessions.apply_live(
            TARGET, working=False, capture_generation=current["session_generation"],
            capture_liveness="idle", pane_status="pane_alive",
        )

        async def pending(*args, **kwargs):
            return EventProof("pending", TARGET, 0)

        monkeypatch.setattr(comms, "_durable_submission_evidence", pending)
        await comms.submit_context_compact(
            TARGET, "/compact", expected_generation=current["created_at"], before_input=pending,
        )
    [compact] = lines(caplog)
    assert (compact["provider"], compact["path"], compact["baseline"]) == ("claude", "compact", "allow")

    caplog.clear()
    tmux = RecordingTmux(screen=f"READY\n{frame('claude_bash')}")
    async with delivery(tmux, None) as (_, _, spawnctl):
        with pytest.raises(VerbError):
            await spawnctl.spawn({
                "session_name": NAME, "request_id": "a14b-spawn", "idempotency_key": "a14b-spawn",
                "objective": "Exercise observation", "command": "run", "prompt": BODY,
            }, HOST)
    [spawn] = lines(caplog)
    assert (spawn["path"], spawn["boundary"], spawn["baseline"]) == ("spawn", "before_paste", "refuse")
    assert spawn["attempt_hash"] == hashed("a14b-spawn")


@pytest.mark.asyncio
async def test_trust_enter_is_observed_outside_the_composer_grammar(caplog):
    caplog.set_level("INFO", logger=LOGGER)
    tmux = RecordingTmux(screen=TRUST)
    tmux_transport.a14b_observed(False, TRUST, "trust_enter", provider="codex", path="trust")
    await tmux.send_enter(NAME)
    assert tmux.actions == ["Enter"]
    [line] = lines(caplog)
    assert (line["path"], line["boundary"], line["baseline"], line["decision"]) == (
        "trust", "trust_enter", "allow", "not_ready")
    assert line["attempt_hash"] is None


def neutralize(monkeypatch):
    """Remove every Step 2 hook so the same script runs as Step 1 alone."""
    unchanged = lambda refused, *args, **kwargs: refused  # noqa: E731
    monkeypatch.setattr(comms_module, "a14b_observed", unchanged)
    monkeypatch.setattr(tmux_transport, "a14b_observed", unchanged)
    monkeypatch.setattr(tmux_transport, "_a14b_take", lambda boundaries: {"boundary": boundaries[0]})
    monkeypatch.setattr(tmux_transport, "_a14b_evaluate", lambda *args: None)
    monkeypatch.setattr(tmux_transport, "_a14b_emit", lambda *args: None)


def break_observation(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("observation failure")

    for name in ("positive_composer_decision", "composer_shape", "composer_redacted_tail"):
        monkeypatch.setattr(boot_ready, name, broken)


JOURNEYS = [
    pytest.param("tell", "claude", CLAUDE_IDLE, None, id="claude-composer"),
    pytest.param("tell", "codex", CODEX_IDLE, None, id="codex-composer"),
    pytest.param("tell", "claude", numbered_draft("claude", "1. Existing draft"), None, id="claude-draft"),
    pytest.param("tell", "codex", numbered_draft("codex", "1. Existing draft"), None, id="codex-draft"),
    pytest.param("tell", "claude", CLAUDE_COMPOSER, None, id="unknown-layout"),
    pytest.param("tell", "claude", frame("claude_bash"), None, id="picker-before-paste"),
    pytest.param("tell", "codex", CODEX_IDLE, frame("codex_command"), id="picker-after-paste"),
    pytest.param("send", "claude", CLAUDE_IDLE, None, id="send-claude"),
    pytest.param("send", "codex", "", None, id="send-unreadable"),
]


async def run_journey(verb, provider, screen, after_paste):
    tmux = RecordingTmux(screen=screen, after_paste=after_paste,
                         submitted_screen=codex_submitted_screen if provider == "codex" else None)
    async with delivery(tmux, provider) as (store, comms, _):
        try:
            ids = {"tell_id": "a14b-same"} if verb == "tell" else {"request_id": "a14b-same"}
            reply = await getattr(comms, verb)(message(**ids))
        except VerbError as exc:
            reply = {"code": exc.code, **exc.extra}
        row = await store.get_tell_delivery("a14b-same") if verb == "tell" else None
    keys = ("code", "phase", "delivery", "delivery_status", "submission_confirmed", "submission_attempts",
            "do_not_resubmit", "confirmation_pending")
    return (tmux.actions, tmux.body, {key: reply.get(key) for key in keys},
            (row or {}).get("delivery", {}).get("delivery_status"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("verb", "provider", "screen", "after_paste"), JOURNEYS)
@pytest.mark.parametrize("variant", ["neutralized", "broken"])
async def test_observation_never_changes_the_outcome(verb, provider, screen, after_paste, variant, monkeypatch):
    observed = await run_journey(verb, provider, screen, after_paste)
    with monkeypatch.context() as patch:
        (neutralize if variant == "neutralized" else break_observation)(patch)
        baseline = await run_journey(verb, provider, screen, after_paste)
    assert observed == baseline
