"""An agent's chat title has at most five words. The operator names a chat freely."""
import asyncio

import launch
import ledger
import thread_chat
from test_loopback_privileged_rpc import scratch_daemon
from test_seat_mutation_authority import HOST, _bind_desk, _fleet, _operator, rpc

FIVE, SIX = "Fix late reminders after restarts", "Fix the late reminders after restarts"


def test_an_agent_title_of_six_words_is_refused_and_the_old_one_stays(tmp_path, monkeypatch):
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            _bind_desk(daemon, seats["desk"][0])
            child = seats["child"][0]
            title = lambda text, by, source="agent": rpc(  # noqa: E731
                daemon, "rename", as_seat=seats[by], stream_id=child, display_name=text, source=source)
            assert (await title(f"  {FIVE.replace(' ', '  ')} ", "child"))["type"] == "rename.ok"
            before = (await store.fetch_session(HOST, "child"))["title"]
            # An agent that claims to be the operator is still an agent.
            for by, source in ((by, source) for by in ("child", "parent", "desk") for source in ("agent", "manual")):
                reply = await title(SIX, by, source)
                assert (reply["type"], reply["error_code"]) == ("rename.error", "title_too_long"), reply
                assert "6 words" in reply["error"] and "at most 5" in reply["error"]
                assert (await store.fetch_session(HOST, "child"))["title"] == before
                assert daemon.sessions.get(child)["title"] == before
            # Dashes and dots between words are not words.
            assert (await title("Fix late reminders - after restarts", "child"))["type"] == "rename.ok"
    asyncio.run(run())


def test_the_operator_names_a_chat_freely(tmp_path, monkeypatch):
    """The phone sends no source, which counts as an agent's. The browser sends manual."""
    async def run():
        async with scratch_daemon(tmp_path, monkeypatch) as (daemon, store, _, _):
            seats = await _fleet(daemon, store)
            credential = _operator(daemon)
            for source in ({}, {"source": "manual"}):
                name = SIX + " " + (source.get("source") or "phone")
                reply = await rpc(daemon, "rename", credential=credential, stream_id=seats["child"][0], display_name=name, **source)
                assert reply["type"] == "rename.ok", reply
                assert (await store.fetch_session(HOST, "child"))["title"] == name
    asyncio.run(run())


def test_every_text_that_asks_for_a_title_names_the_limit():
    for text in (ledger.NUDGE_TITLE_TEXT, thread_chat.title_text("thr-1"), launch.VISIBLE_SESSION_METADATA_INSTRUCTION):
        assert "two or three words, five at most" in text and "2-7" not in text
