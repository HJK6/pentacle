"""A message reaches the session it was accepted for, or nobody.

The session closes while a message is on its way and another one opens under
the same name. The tmux stand-in keeps panes apart by ID, as tmux does.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

import comms as comms_module
from sessions import VerbError
from test_assistant_composite_addressing import HOST, SEAT_B, SENDER, _run
from test_send_semantics import PNG, SHA, _submitted
from tmux_transport import RECIPIENT, Recipient, Tmux

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
NAME = SEAT_B.split(":", 1)[1]
WORDS = "private words"
STALE = "stale_session_generation"


class Panes(Tmux):
    """The real transport over panes that keep their own input."""

    def __init__(self):
        super().__init__()
        self.active, self.typed, self.buffers, self.calls = {}, {}, {}, []
        self.swap = self.at = None
        self.after = False

    def reopen(self, name):
        """Another pane takes the name; tmux never uses the old ID again."""
        self.typed[pane := f"%{len(self.typed) + 1}"] = []
        self.active[name] = pane

    def _pane(self, target):
        if target.startswith("%"):
            return target if target in self.active.values() else None
        return self.active.setdefault(target[1:-1], None) or self.reopen(target[1:-1]) or self.active[target[1:-1]]

    async def run(self, verb, *args, **_options):
        step = "Escape" if args[-1:] == ("Escape",) else "Enter" if args[-1:] == ("Enter",) else verb
        self.calls.append(step)
        if self.at == step and not self.after:
            await self._replace()
        result = self._answer(verb, args)
        if self.at == step and self.after:
            await self._replace()
        return result

    async def _replace(self):
        self.at = None
        await self.swap()

    def _answer(self, verb, args):
        if verb == "load-buffer":
            self.buffers[args[1]] = Path(args[2]).read_text()
            return 0, ""
        if verb == "delete-buffer":
            return 0, ""
        target = args[args.index("-t") + 1]
        pane = self._pane(target)
        if verb == "display-message":
            values = {"pane_in_mode": "0", "pane_id": pane} if pane else {}
            return 0, re.sub(r"#\{(\w+)\}", lambda m: values.get(m[1], ""), args[-1]) + "\n"
        if pane is None:
            return 1, f"can't find pane: {target}\n"
        if verb == "capture-pane":
            done = [text for text in self.typed[pane] if text not in ("Enter", "Escape")]
            return 0, "❯ \n" + (_submitted(done[-1]) if done and self.typed[pane][-1] == "Enter" else "")
        self.typed[pane].append(self.buffers[args[args.index("-b") + 1]] if verb == "paste-buffer" else args[-1])
        return 0, ""


async def rig(h, monkeypatch, *, provider="claude", host=HOST):
    """Give the harness panes with IDs; `swap` closes the seat and opens another under its name."""
    h.panes = panes = Panes()
    monkeypatch.setattr(h.comms.spawnctl, "tmux", panes)
    if provider != "claude" or host != HOST:
        await h.sessions.mark_closed(HOST, NAME, close_kind="session_close")
        await h.sessions.open(host, NAME, provider=provider, pane_status="pane_alive")
        await h.sessions.refresh()
    h.old = panes._pane(f"={NAME}:")
    h.swapped = None

    async def swap():
        if h.swapped is not None:
            return
        panes.reopen(NAME)

        async def replace():
            await h.sessions.mark_closed(host, NAME, close_kind="session_close")
            await h.sessions.open(host, NAME, provider=provider, pane_status="pane_alive")
            await h.sessions.refresh()
        # A send that holds the seat's lifecycle lock makes the new session wait.
        h.swapped = asyncio.create_task(replace())
        loop = asyncio.get_running_loop()
        end = loop.time() + 0.5
        while not h.swapped.done() and loop.time() < end:
            await asyncio.wait({h.swapped}, timeout=0.02)
    panes.swap = swap


def stop(h, monkeypatch, step):
    """Replace the seat at one step of the delivery."""
    if step in ("before-route", "after-route"):
        resolve = h.comms._resolve_route

        async def route(msg, *, verb):
            if step == "before-route":
                await h.panes.swap()
            result = await resolve(msg, verb=verb)
            if step == "after-route":
                await h.panes.swap()
            return result
        monkeypatch.setattr(h.comms, "_resolve_route", route)
    else:
        verb, _, when = step.partition(":")
        h.panes.at, h.panes.after = verb, when == "after"


async def deliver(h, verb, *, key="one", to=SEAT_B, **extra):
    msg = {"to_stream_id": to, "text": WORDS, "from_stream_id": SENDER, "_auth_context": h.peer(),
           "request_id": key, **({"msg_id": 7} if verb == "send" else {"tell_id": key}), **extra}
    try:
        reply = await (h.server._on_send if verb == "send" else h.server._on_tell)(msg)
    except VerbError as exc:
        reply = {"error_code": exc.code, **exc.extra}
    if h.swapped is not None:
        await h.swapped
    return reply


def refused(reply):
    return reply.get("error_code") or (reply.get("delivery") == "not_landed" and reply.get("reason"))


def strangers(h):
    return {pane: typed for pane, typed in h.panes.typed.items() if pane != h.old and typed}


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("verb", ["send", "tell"])
@pytest.mark.parametrize("step", ["before-route", "after-route", "load-buffer:after", "paste-buffer"])
def test_a_replaced_recipient_gets_nothing_and_the_id_stays_refused(tmp_path, monkeypatch, provider, verb, step):
    async def journey(h):
        await rig(h, monkeypatch, provider=provider)
        stop(h, monkeypatch, step)
        first = await deliver(h, verb)
        assert h.swapped is not None and strangers(h) == {} and h.panes.typed[h.old] == []
        assert refused(first) == STALE, first
        again = await deliver(h, verb)
        assert refused(again) == STALE and strangers(h) == {}, again
        # The new session is reachable under a new ID.
        assert refused(await deliver(h, verb, key="two")) is not STALE
        [typed] = strangers(h).values()
        assert WORDS in typed[0] and typed[1:] == ["Enter"]

    _run(tmp_path, journey)


@pytest.mark.parametrize("verb", ["send", "tell"])
def test_a_replacement_before_enter_gets_no_key(tmp_path, monkeypatch, verb):
    async def journey(h):
        await rig(h, monkeypatch)
        stop(h, monkeypatch, "Enter")
        await deliver(h, verb)
        assert WORDS in h.panes.typed[h.old][0]
        assert strangers(h) == {}
        await deliver(h, verb)
        assert strangers(h) == {}

    _run(tmp_path, journey)


@pytest.mark.parametrize("verb", ["send", "tell"])
@pytest.mark.parametrize("step", ["after-route", "display-message:after", "Escape"])
def test_an_urgent_message_presses_no_escape_in_the_new_session(tmp_path, monkeypatch, verb, step):
    async def journey(h):
        await rig(h, monkeypatch)
        stop(h, monkeypatch, step)
        reply = await deliver(h, verb, urgent=True)
        assert strangers(h) == {} and refused(reply) == STALE, reply

    _run(tmp_path, journey)


# A Claude send holds the seat's lifecycle lock here, so no other session can open under the name.
@pytest.mark.parametrize("verb,provider", [("send", "codex"), ("tell", "codex"), ("tell", "claude")])
@pytest.mark.parametrize("urgent", [False, True])
def test_a_pane_read_after_the_replacement_is_not_used(tmp_path, monkeypatch, verb, provider, urgent):
    """The pane is already the new session's; only the look that follows can tell."""
    async def journey(h):
        await rig(h, monkeypatch, provider=provider)
        stop(h, monkeypatch, "display-message")
        reply = await deliver(h, verb, urgent=urgent)
        assert h.swapped is not None and strangers(h) == {} and refused(reply) == STALE, reply

    _run(tmp_path, journey)


@pytest.mark.parametrize("verb", ["send", "tell"])
@pytest.mark.parametrize("urgent", [False, True])
def test_an_unchanged_recipient_gets_one_input(tmp_path, monkeypatch, verb, urgent):
    async def journey(h):
        await rig(h, monkeypatch)
        reply = await deliver(h, verb, urgent=urgent)
        assert not refused(reply), reply
        keys = h.panes.typed[h.old]
        assert [k for k in keys if WORDS not in k] == ["Escape"] * urgent + ["Enter"]
        assert len(keys) == 2 + urgent and strangers(h) == {}
        await deliver(h, verb, urgent=urgent)
        assert len(keys) == 2 + urgent

    _run(tmp_path, journey)


@pytest.mark.parametrize("verb", ["send", "tell"])
def test_a_verified_successor_gets_the_message_once(tmp_path, monkeypatch, verb):
    async def journey(h):
        await rig(h, monkeypatch)
        resolve = h.comms._resolve_route

        async def hand_off(msg, *, verb):
            if h.sessions.get(SEAT_B) is not None:
                await h.sessions.open(HOST, "seat-next", provider="claude", pane_status="pane_alive",
                                      handoff_from_stream_id=SEAT_B)
                await h.sessions.mark_closed(HOST, NAME, close_kind="session_close")
                await h.sessions.refresh()
            return await resolve(msg, verb=verb)
        monkeypatch.setattr(h.comms, "_resolve_route", hand_off)
        for _ in range(2):
            reply = await deliver(h, verb)
            assert not refused(reply), reply
        after = h.panes.typed[h.panes.active["seat-next"]]
        assert h.panes.typed[h.old] == [] and len(after) == 2 and WORDS in after[0]

    _run(tmp_path, journey)


@pytest.mark.parametrize("verb", ["send", "tell"])
def test_a_successor_of_the_replacement_is_not_followed(tmp_path, monkeypatch, verb):
    async def journey(h):
        await rig(h, monkeypatch)
        resolve = h.comms._resolve_route

        async def replaced_then_handed_off(msg, *, verb):
            if h.swapped is None:
                await h.panes.swap()
                await h.swapped
                await h.sessions.open(HOST, "seat-next", provider="claude", pane_status="pane_alive",
                                      handoff_from_stream_id=SEAT_B)
                await h.sessions.mark_closed(HOST, NAME, close_kind="session_close")
                await h.sessions.refresh()
            return await resolve(msg, verb=verb)
        monkeypatch.setattr(h.comms, "_resolve_route", replaced_then_handed_off)
        assert refused(await deliver(h, verb)) == STALE
        assert refused(await deliver(h, verb)) == STALE
        assert strangers(h) == {}

    _run(tmp_path, journey)


def test_a_photo_for_a_replaced_recipient_names_no_file(tmp_path, monkeypatch):
    async def journey(h):
        await rig(h, monkeypatch)
        stage = h.comms.stage_attachments

        async def staged(target, attachments):
            paths = await stage(target, attachments)
            await h.panes.swap()
            return paths
        monkeypatch.setattr(h.comms, "stage_attachments", staged)
        photo = [{"key": SHA, "sha256": SHA, "mime": "image/png", "size": len(PNG)}]
        reply = await deliver(h, "send", attachments=photo)
        assert refused(reply) == STALE and strangers(h) == {} and h.panes.typed[h.old] == [], reply

    _run(tmp_path, journey)


@pytest.mark.parametrize("verb", ["send", "tell"])
def test_a_private_note_from_the_client_is_ignored(tmp_path, monkeypatch, verb):
    async def journey(h):
        await rig(h, monkeypatch)
        before = h.sessions.get(SEAT_B)
        await h.panes.swap()
        await h.swapped
        # Naming the old session would refuse, naming the new one would hide a replacement.
        reply = await deliver(h, verb, _recipient=(before["created_at"], before["session_generation"]))
        assert not refused(reply), reply

    _run(tmp_path, journey)


@pytest.mark.parametrize("verb", ["send", "tell"])
def test_no_pane_id_sends_nothing(tmp_path, monkeypatch, verb):
    async def journey(h):
        await rig(h, monkeypatch)
        answer = h.panes._answer
        monkeypatch.setattr(h.panes, "_answer", lambda v, a: (0, "0\n") if v == "display-message" else answer(v, a))
        reply = await deliver(h, verb)
        assert refused(reply) == STALE and h.panes.typed[h.old] == [], reply
        assert "paste-buffer" not in h.panes.calls

    _run(tmp_path, journey)


@pytest.mark.parametrize("verb", ["send", "tell"])
def test_a_message_to_the_front_desk_follows_the_role(tmp_path, monkeypatch, verb):
    from test_assistant_composite_addressing import ALIAS, SEAT_A

    async def journey(h):
        await rig(h, monkeypatch)
        desk = SEAT_A.split(":", 1)[1]
        old = h.panes._pane(f"={desk}:")

        async def replaced():
            h.panes.reopen(desk)
        h.panes.swap, h.panes.at = replaced, "paste-buffer"
        first = await deliver(h, verb, to=ALIAS)
        assert refused(first) == "assistant_binding_stale" and h.panes.typed[old] == [], first
        await h.move_to_b()
        again = await deliver(h, verb, to=ALIAS)
        assert not refused(again), again
        assert WORDS in h.panes.typed[h.old][0] and h.panes.typed[h.panes.active[desk]] == []

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("step", ["load-buffer:after", "paste-buffer"])
@pytest.mark.parametrize("restaged", [False, True])
def test_a_tell_reserved_at_the_pane_reaches_no_replacement(tmp_path, monkeypatch, step, restaged):
    async def journey(h):
        await rig(h, monkeypatch)
        prepare, attempts = h.comms._prepare_tell_input, []

        async def reserve(*args):
            attempts.append(1)
            if restaged and len(attempts) == 1:
                stop(h, monkeypatch, step)
                raise comms_module._RestageNotice("restaged words")
            await prepare(*args)
        monkeypatch.setattr(h.comms, "_prepare_tell_input", reserve)
        if not restaged:
            stop(h, monkeypatch, step)
        with pytest.raises(VerbError) as error:
            await h.comms.tell({"stream_id": SEAT_B, "message": WORDS, "tell_id": "work",
                                "_thread_work_check": lambda *_: None})
        await h.swapped
        assert error.value.code == STALE and strangers(h) == {} and h.panes.typed[h.old] == []
        assert h.panes.calls.count("load-buffer") == 1 + restaged
        # The daemon's own queue decides again; the unsent reservation does not block it.
        assert await h.store.get_tell_delivery("work") is None

    _run(tmp_path, journey)


@pytest.mark.parametrize("verb", ["send", "tell"])
@pytest.mark.parametrize("step", ["load-buffer:after", "paste-buffer", "Escape"])
def test_a_seat_on_another_machine_is_fixed_to_its_pane(tmp_path, monkeypatch, verb, step):
    """The real SSH command line; the peer's tmux is a script with one session."""
    from hosts import Hosts
    from machines import MachineConfig

    def executable(name, script):
        path = tmp_path / name
        path.write_text("#!/bin/sh\nset -eu\ncd " + str(tmp_path) + "\n" + script)
        path.chmod(0o700)
        return str(path)

    ssh = executable("ssh", """
        for arg do :; done
        exec /bin/sh -c "$arg"
    """)
    tmux = executable("tmux", """
        echo "$1" >> calls
        verb=$1; target=; prior=
        for arg do [ "$prior" != -t ] || target=$arg; prior=$arg; done
        pane=$(cat pane)
        case "$verb" in
          display-message) echo "0  $pane"; exit ;;
          load-buffer) cp "$4" staged; exit ;;
          delete-buffer) exit ;;
        esac
        case "$target" in %*) [ "$target" = "$pane" ] || { echo "can't find pane: $target"; exit 1; } ;; esac
        case "$verb" in
          capture-pane) echo '❯ ' ;;
          paste-buffer) cat staged >> "typed$pane" ;;
          send-keys) echo "$arg" >> "typed$pane" ;;
        esac
    """)
    (tmp_path / "pane").write_text("%7")
    hosts = Hosts(HOST, {"peer": MachineConfig("peer", "fixture", tmux)}, ssh_bin=ssh)
    hosts.breakers["peer"].online = True
    run = Tmux.run

    async def journey(h):
        await rig(h, monkeypatch, host="peer")
        monkeypatch.setattr(h.comms, "hosts", hosts)
        swap = h.panes.swap

        async def stopping(self, verb, *args, **options):
            at, _, after = step.partition(":")
            here = verb == at or args[-1:] == (at,)
            if here and not after and h.swapped is None:
                (tmp_path / "pane").write_text("%8")
                await swap()
            done = await run(self, verb, *args, **options)
            if here and after and h.swapped is None:
                (tmp_path / "pane").write_text("%8")
                await swap()
            return done
        monkeypatch.setattr(Tmux, "run", stopping)
        reply = await deliver(h, verb, to=f"peer:{NAME}", urgent=step == "Escape")
        assert h.swapped is not None and refused(reply) == STALE, reply
        assert not list(tmp_path.glob("typed%*"))
        assert refused(await deliver(h, verb, to=f"peer:{NAME}")) == STALE
        assert refused(await deliver(h, verb, to=f"peer:{NAME}", key="two")) is not STALE
        assert WORDS in (tmp_path / "typed%8").read_text() and not (tmp_path / "typed%7").exists()

    _run(tmp_path, journey)


@pytest.mark.parametrize("verb", ["send", "tell"])
def test_a_refused_forwarded_id_never_reaches_a_later_successor(tmp_path, monkeypatch, verb):
    async def journey(h):
        await rig(h, monkeypatch)

        async def successor(name, of):
            await h.sessions.open(HOST, name, provider="claude", pane_status="pane_alive", handoff_from_stream_id=of)
            await h.sessions.mark_closed(*of.split(":"), close_kind="session_close")
            await h.sessions.refresh()
        resolve = h.comms._resolve_route

        async def route(msg, *, verb):
            result = await resolve(msg, verb=verb)
            if h.swapped is None:
                # The successor's name changes hands after routing.
                async def replace():
                    await h.sessions.mark_closed(HOST, "seat-next", close_kind="session_close")
                    await h.sessions.open(HOST, "seat-next", provider="claude", pane_status="pane_alive")
                    await h.sessions.refresh()
                await replace()
                h.swapped = asyncio.create_task(asyncio.sleep(0))
            return result
        await successor("seat-next", SEAT_B)
        monkeypatch.setattr(h.comms, "_resolve_route", route)
        assert refused(await deliver(h, verb)) == STALE
        await successor("seat-last", f"{HOST}:seat-next")
        # Reopening the name ended the lineage, so the second try finds no session at all.
        assert refused(await deliver(h, verb)) == "unknown_session"
        assert strangers(h) == {}

    _run(tmp_path, journey)


def test_a_closed_pane_takes_no_input_from_a_real_tmux(isolated_tmux_env):
    """tmux itself refuses the old ID while another session holds the name."""
    async def go():
        tmux = Tmux(isolated_tmux_env)
        replace_at = [None]

        async def replace():
            await tmux.kill_session("v2-owned")
            await tmux.new_session("v2-owned", "exec cat")

        async def look():
            if replace_at[0] == "look":
                await replace()
        try:
            # A second session keeps the server, and with it the pane numbering.
            await tmux.new_session("v2-other", "exec cat")
            await tmux.new_session("v2-owned", "exec cat")
            for step in ("look", "missing"):
                replace_at[0] = step
                name = "v2-owned" if step == "look" else "v2-missing"
                token = RECIPIENT.set(Recipient(name, look, lambda: VerbError(STALE, "gone", phase="not_started")))
                try:
                    with pytest.raises(VerbError) as error:
                        await tmux.paste(name, WORDS)
                finally:
                    RECIPIENT.reset(token)
                assert (error.value.code, error.value.extra["phase"]) == (STALE, "not_started")
            assert WORDS not in await tmux.capture("v2-owned")
            token = RECIPIENT.set(Recipient("v2-owned", look, None))
            try:
                await tmux.paste("v2-owned", WORDS)
            finally:
                RECIPIENT.reset(token)
            assert WORDS in await tmux.capture("v2-owned")
        finally:
            await tmux.run("kill-server")
    asyncio.run(go())
