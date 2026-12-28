"""Codex must keep its commissioned model: no key on a model offer, no unnoticed change."""

import asyncio
from pathlib import Path

import pytest

from codex_guard_world import AGENT, DESK, HOST, LEAD, message, now, play, settings, turn
import launch
import tmux_transport
from codex_rollout_norm import normalize_codex_rollout_record, normalize_codex_rollout_records_grouped
from sessions import VerbError
from store import Store

NAME = "codex-seat"
STREAM = f"{HOST}:{NAME}"
COMPOSER = "• Done.\n\n› Ask Codex to do anything\n\n  gpt-6.3-astra high · ~/project"
# Both screens were captured from Codex 0.177.3 with a local fake provider that reported 91 percent.
OFFER = ("• Done.\n\n"
         "  Approaching rate limits\n"
         "  Switch to gpt-6-luna for lower credit usage?\n\n"
         "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
         "  2. Keep current model\n"
         "  3. Keep current model (never show again)  Hide future rate limit reminders about switching models\n\n"
         "  enter select · esc back")
WRAPPED = ("  Approaching rate limits\n"
           "  Switch to gpt-6-luna for lower credit\n"
           "  usage?\n\n"
           "› 1. Switch to gpt-6-luna\n"
           "  2. Keep current model\n"
           "  3. Keep current model (never show again)\n\n"
           "  enter select · esc back")
# Any other list counts too: the service does not know every question.
MODEL_LIST = ("  Select Model and Effort\n\n"
              "› 1. GPT-6.3-Astra (current)  Our most capable and intuitive model.\n"
              "  2. GPT-6.2-Sol              Fast, go-to model for coding and everyday work.\n"
              "↓\n"
              "  enter select · esc back")


class Pane(tmux_transport.Tmux):
    """The real transport over a recorded terminal. `later` replaces the screen after the paste."""

    def __init__(self, screen, later=None, *, f12=False, reads=lambda screen: (0, screen)):
        super().__init__(host=HOST)
        if f12:
            self.agents.opened({"stream_id": STREAM, "session_generation": "g", "submit_key_generation": "g"})
        self.screen, self.later, self.keys, self.reads, self.pasted = screen, later, [], reads, None

    async def run(self, *args, stdin=None, timeout=10.0):
        if args[0] == "capture-pane":
            return self.reads(self.screen)
        if args[0] == "display-message":
            return 0, "0"
        if args[0] == "load-buffer":
            self.pasted = Path(args[-1]).read_text()
        if args[0] == "paste-buffer":
            self.keys.append("paste")
            self.screen = self.later or self.screen
        elif args[0] == "send-keys":
            self.keys.append(args[-1])
        return 0, ""


def type_into(pane, call):
    async def scenario():
        try:
            await call(pane)
        except VerbError as exc:
            return exc
    return asyncio.run(scenario())


CALLS = {
    "paste": lambda pane: pane.paste(NAME, "next task"),
    "compaction": lambda pane: pane.paste_compact(NAME, "/compact"),
    "enter": lambda pane: pane.send_enter(NAME),
    "compaction_enter": lambda pane: pane.send_enter_compact(NAME),
}


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize("screen", [OFFER, WRAPPED, MODEL_LIST], ids=["wide", "narrow", "other_list"])
def test_nothing_is_typed_on_an_open_list(call, screen) -> None:
    pane = Pane(screen)
    refused = type_into(pane, CALLS[call])
    assert pane.keys == []
    assert refused is not None and refused.extra["phase"] == "not_started"


def test_an_offer_that_appears_after_the_paste_gets_no_enter() -> None:
    pane = Pane(COMPOSER, later=OFFER)
    refused = type_into(pane, CALLS["paste"])
    assert pane.keys == ["paste"]
    # The text may be in the pane: uncertain, never unsent.
    assert refused is not None and refused.extra["phase"] == "body_maybe_pasted"


LINE = "─" * 60
FRAMED = f"• Done.\n\n{LINE}\n› 1. first\n  2. second\n{LINE}\n  esc to interrupt"
CLAUDE = f"● Done.\n{LINE}\n❯ 1. first\n  2. second\n{LINE}\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"


@pytest.mark.parametrize("f12", [False, True], ids=["older_agent", "agent_with_f12"])
@pytest.mark.parametrize("screen", [COMPOSER, OFFER + "\n" + COMPOSER,
                                    COMPOSER.replace("Ask Codex to do anything", "1. first\n  2. second"),
                                    FRAMED, CLAUDE],
                         ids=["composer", "old_offer", "draft_like_a_list", "framed_draft", "claude_draft"])
def test_a_normal_composer_receives_the_message(screen, f12) -> None:
    pane = Pane(screen, f12=f12)
    assert type_into(pane, CALLS["paste"]) is None
    assert pane.keys == ["paste", "F12" if f12 else "Enter"]
    assert type_into(pane, CALLS["enter"]) is None
    assert pane.keys[-1] == ("F12" if f12 else "Enter")


def test_a_screen_that_cannot_be_read_gets_nothing() -> None:
    for call in CALLS.values():
        pane = Pane(COMPOSER, reads=lambda screen: (1, "no server running"))
        refused = type_into(pane, call)
        assert pane.keys == []
        assert (refused.code, refused.extra["phase"]) == ("screen_unreadable", "not_started")


# Seen on Codex 0.177.3: these endings open a suggestion list, which takes F12. Codex drops the space.
@pytest.mark.parametrize("text, pasted", [
    ("/status", "/status "), ("look at @notes", "look at @notes "), ("use $skill", "use $skill "),
    ("/status now", "/status now"), ("a/b", "a/b"), ("mail a@b.c", "mail a@b.c"), ("@notes is old", "@notes is old"),
    ("first\n/status", "first\n/status")])
def test_a_suggestion_list_does_not_swallow_the_key(text, pasted) -> None:
    for f12, expected in ((True, pasted), (False, text)):
        pane = Pane(COMPOSER, f12=f12)
        assert type_into(pane, lambda pane: pane.paste(NAME, text)) is None
        assert pane.pasted == expected


def test_only_the_first_trust_question_gets_a_key_while_a_list_is_open() -> None:
    pane = Pane("  Trust this folder?\n\n› 1. Yes, continue\n  2. No, quit\n\n  Press enter to continue", f12=True)
    assert type_into(pane, CALLS["enter"]).code == "choice_list_open"
    assert type_into(pane, lambda pane: pane.answer_first_trust(NAME)) is None
    assert pane.keys == ["Enter"]


def test_the_key_belongs_to_one_session_and_survives_a_restart(tmp_path) -> None:
    async def scenario():
        path = str(tmp_path / "key.db")
        store = Store(path)
        store.start()
        try:
            for name, key in (("new", "g1"), ("older", None)):
                await store.open_session(HOST, name, provider="codex", session_generation="g1",
                                         submit_key_generation=key)
            assert [store.agents.submit_key(f"{HOST}:{name}") for name in ("new", "older")] == ["F12", "Enter"]
        finally:
            store.stop()
        store = Store(path)
        store.start()
        try:
            assert store.agents.submit_key(f"{HOST}:new") == "F12"
            # A service without the column reopens the name with an agent that has only Enter.
            await store.submit(lambda conn: conn.execute(
                "UPDATE v2_session_generations SET generation='g2' WHERE session_name='new'").connection.commit())
        finally:
            store.stop()
        store = Store(path)
        store.start()
        try:
            assert store.agents.submit_key(f"{HOST}:new") == "Enter"
        finally:
            store.stop()
    asyncio.run(scenario())


@pytest.mark.parametrize("changes", [
    [("gpt-6-luna", "medium"), ("gpt-6-luna", "high"), ("gpt-6-luna", "medium")],
    [("gpt-6-luna", "high")],
    [("gpt-6.3-astra", "medium")],
    [("gpt-6-luna", "medium"), ("gpt-6.3-astra", "high")],
], ids=["accepted_offer", "model_only", "effort_only", "back_again"])
def test_any_difference_is_one_stop_that_stays(tmp_path, changes) -> None:
    """An accepted offer writes the first sequence within a few milliseconds. The rule does not depend on it."""
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        await world.guard.catch_up(AGENT)
        assert world.stop() is None
        for change in changes:
            world.write(settings(*change))
            await world.guard.catch_up(AGENT)
        world.write(turn("gpt-6.3-astra"))
        await world.guard.catch_up(AGENT)
        assert world.stop()["stop_cause"] == "model"
        assert await world.sql("SELECT count(DISTINCT episode_id) FROM v2_routing_integrity_audit") == [(1,)]
        row = await world.store.fetch_session(HOST, "agent")
        assert (row["effective_model"], row["effective_effort"]) == ("gpt-6.3-astra", "high")
        # One message each for the desk and the lead, not one per turn.
        assert await world.told() == {DESK: 1, LEAD: 1}
    play(tmp_path, scenario)


def test_the_message_names_order_and_reality_and_the_way_out(tmp_path) -> None:
    async def scenario(world):
        world.write(turn("gpt-6-luna", "medium"))
        await world.guard.catch_up(AGENT)
        [(body,)] = await world.sql("SELECT body FROM v2_outbound_notices WHERE recipient_stream_id=?", DESK)
        for part in (AGENT, "gpt-6-luna/medium", "gpt-6.3-astra/high", "lift the stop or replace"):
            assert part in body
        row = await world.store.fetch_session(HOST, "agent")
        assert (row["effective_model"], row["effective_effort"]) == ("gpt-6-luna", "medium")
        assert world.sessions.get(AGENT)["routing_integrity"] == "mismatch"
    play(tmp_path, scenario)


def test_a_commissioned_luna_agent_is_not_stopped(tmp_path) -> None:
    async def scenario(world):
        world.write(turn("gpt-6-luna", "medium"), settings("gpt-6-luna", "medium"))
        await world.guard.catch_up(AGENT)
        assert world.stop() is None and await world.told() == {}
    play(tmp_path, scenario, requested_model="gpt-6-luna", requested_effort="medium")


def test_nothing_before_a_full_page_of_records_is_skipped(tmp_path) -> None:
    async def scenario(world):
        world.write(turn("gpt-6.3-astra"))
        await world.guard.catch_up(AGENT)
        world.write(turn("gpt-6-luna", "medium"), *(message(n) for n in range(65)), turn("gpt-6.3-astra"))
        await world.guard.catch_up(AGENT)
        assert world.stop()["stop_cause"] == "model"
    play(tmp_path, scenario)


def test_records_of_another_session_are_ignored(tmp_path) -> None:
    async def scenario(world):
        old = {**turn("gpt-6-luna", "medium"), "timestamp": "2020-01-01T00:00:00.000Z"}
        other = settings("gpt-6-luna", "medium")
        other["payload"]["thread_id"] = "forked-child"
        world.write(old, other, turn("gpt-6.3-astra"))
        await world.guard.catch_up(AGENT)
        assert world.stop() is None
    play(tmp_path, scenario)


def test_a_reroute_with_a_known_target_is_a_difference(tmp_path) -> None:
    async def scenario(world):
        reroute = {"type": "event_msg", "timestamp": now(), "payload": {"type": "model_reroute"}}
        world.write(reroute)
        await world.guard.catch_up(AGENT)
        assert world.stop() is None
        world.write({**reroute, "payload": {"type": "model_reroute", "to_model": "gpt-6-luna"}})
        await world.guard.catch_up(AGENT)
        assert world.stop()["effective_model"] == "gpt-6-luna"
    play(tmp_path, scenario)


@pytest.mark.parametrize("code", ["cyber_policy", "bio_policy", "misalignment_policy_violation"])
def test_every_policy_refusal_keeps_its_code_on_both_readers(code) -> None:
    record = {"type": "event_msg", "timestamp": "2026-12-20T00:00:00Z", "payload": {
        "type": "task_complete", "turn_id": "refused", "last_agent_message": None,
        "error": {"message": "private-provider-detail", "codex_error_info": code}}}
    local = normalize_codex_rollout_record(record, host=HOST, session_name=NAME, session_id="native")
    [remote] = normalize_codex_rollout_records_grouped([record], host=HOST, session_name=NAME, session_id="native")
    for events in (local, remote):
        assert [event["raw"]["provider_error_code"] for event in events] == [code]
        assert "Do not resubmit" in events[0]["text"]
        assert "private-provider-detail" not in str(events)


@pytest.mark.parametrize("resume", [None, "00000000-0000-4000-8000-000000000001"], ids=["start", "resume"])
def test_codex_starts_without_the_offer_and_with_its_own_submit_key(tmp_path, resume) -> None:
    machine = launch.local_machine("local", cwd=str(tmp_path), codex_bin="/bin/echo",
                                   projects_root=str(tmp_path / "projects"))
    command = launch._codex_command(machine, NAME, "token", launch_model="gpt-6.3-astra", launch_effort="high",
                                    resume_session_id=resume)
    assert "notice.hide_rate_limit_model_nudge=true" in command
    assert 'tui.keymap.composer.submit=["enter","f12"]' in command
