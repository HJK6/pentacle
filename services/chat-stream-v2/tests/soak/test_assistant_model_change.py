"""A fresh own assistant gets another model while messages arrive.

The real setup tool, `main.py`, tmux and `agent-orch assistant model` with the scripted Claude of
`restart_matrix.py`. Explicitly run, never part of the unit gate:

    PENTACLE_FORCE_LIVE_DAEMON=1 python3 -m pytest tests/soak/test_assistant_model_change.py -q
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.soak import fd_resume_matrix as fm
from tests.soak import restart_matrix as rm
from tests.soak.harness import LOCAL_HOST

pytestmark = [pytest.mark.live_daemon, pytest.mark.timeout(900)]
ROOT = Path(__file__).resolve().parents[4]
FIRST, SECOND, THIRD = "claude/claude-opus-5-6/high", "claude/claude-opus-5-5/medium", "claude/claude-haiku-5-5/low"
RULES = "Private rule: keep the list of tents."


class Desk(fm.FdCell):
    """A fresh installation whose assistant was set up as the guide says."""

    def __init__(self, cell):
        super().__init__(cell, assistant_role=None)
        self.operator_token.chmod(0o600)
        self.workspace, self.instructions = cell.daemon.spawn_cwd, cell.root / "instructions.md"
        self.instructions.write_text(RULES)
        cell.set_mode("answer")
        self.pace(0.3)
        cell.daemon.extra_env = {"PENTACLE_ASSISTANT_ROLE": "assistant", "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "0"}
        cell.daemon.start()
        self.receipt = self.setup()
        cell.daemon.stop(signal.SIGTERM)
        cell.daemon.extra_env = dict(self.receipt["daemon_environment"])
        cell.daemon.start()
        assert self.setup("--readback")["activation"] == "restart_binding_verified"

    def pace(self, seconds):
        (self.cell.control / "answer_s").write_text(str(seconds))

    def setup(self, *extra):
        done = subprocess.run([sys.executable, str(ROOT / "tools/bootstrap_assistant.py"), "--url", self.cell.daemon.url,
            "--credential-file", str(self.operator_token), "--physical-host", LOCAL_HOST, "--name", "Nova",
            "--provider", "claude", "--private-workspace", str(self.workspace),
            "--instructions-file", str(self.instructions), *extra], capture_output=True, text=True, timeout=200,
            env={**rm.cli_env(self.cell, None),
                 "PYTHONPATH": os.environ.get("PYTHONPATH", str(ROOT / "services" / "agent-orch"))})
        assert done.returncode == 0, done.stderr
        assert extra or f"Nova will run {FIRST}. To choose another model, add --model and --effort." in done.stderr
        return json.loads(done.stdout)

    def start_model(self, *choice):
        env = {**rm.cli_env(self.cell, None), "AGENT_ORCH_TOKEN": self.operator_token.read_text().strip()}
        return subprocess.Popen([sys.executable, "-m", "agent_orch.cli", "assistant", "model", *choice], env=env,
                                cwd=str(self.cell.root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def model(self, *choice):
        process = self.start_model(*choice)
        out, err = process.communicate(timeout=400)
        self.cell.note("model", choice=choice, rc=process.returncode, stdout=out, stderr=err)
        return process.returncode, out.strip(), err.strip()

    def seat(self):
        return self.binding()["stream_id"].split(":", 1)[1]

    def seats(self):
        return [(r["session_name"], r["status"], r["close_kind"]) for r in self.cell.sql(
            "SELECT session_name,status,close_kind FROM sessions WHERE role='assistant' ORDER BY created_at")]

    def got(self, name, text):
        """How often this agent received the message, also when the text was staged as a file."""
        return sum(text in rm_text(item["text"]) for item in self.cell.inputs(name))

    def envelope(self, name, text):
        return next(rm_text(item["text"]) for item in reversed(self.cell.inputs(name)) if text in rm_text(item["text"]))

    def classify(self, name, text):
        """Mark every message that waits for a first answer, as the assistant has to."""
        chat, dispatch = self.receipt["composite_stream_id"], self.field(name, text, "dispatch_id")
        while True:  # A message can arrive between the look and the mark. Then the service asks for both again.
            waiting = self.cli(name, "assistant", "pending-replies", "--composite-stream-id", chat, "--dispatch-id", dispatch)["json"]
            if not waiting.get("pending_inputs"):
                return
            marks = {key: {"tags": ["general_question"]} for key in waiting["pending_inputs"]}
            done = self.cli(name, "assistant", "classify", "--composite-stream-id", chat, "--dispatch-id", dispatch,
                            "--request-id", "classify:" + dispatch, "--inputs-json", json.dumps(marks))
            assert done["rc"] == 0, done
            if done["json"]["status"] != "coverage_mismatch":
                return

    def field(self, name, text, key):
        return re.search(key + r": (\S+)", self.envelope(name, text))[1]

    def answer(self, name, text, words):
        self.classify(name, text)
        dispatch = self.field(name, text, "dispatch_id")
        done = self.cli(name, "assistant", "publish", "--request-id", "publish:" + dispatch,
                        "--composite-stream-id", self.receipt["composite_stream_id"], "--dispatch-id", dispatch,
                        "--reply-to-message-id", self.field(name, text, "reply_to_message_id"), "--publish-kind", "prose",
                        "--response-state", "final", "--message", words, "--tag", "general_question", "--owes", "none")
        assert done["rc"] == 0, done["stdout"][-900:] + done["stderr"][-900:]


def rm_text(text):
    staged = re.search(r"Read (/\S+)", text)
    return Path(staged[1]).read_text() if staged and Path(staged[1]).is_file() else text


def ask(desk, text):
    host, name = desk.receipt["composite_stream_id"].split(":", 1)
    key = "in-" + re.sub(r"\W", "-", text)
    reply = desk.op({"type": "send", "host": host, "session_name": name, "text": text, "optimistic_id": key})
    desk.cell.note("ask", text=text, reply=reply)
    return {"optimistic_id": key, "reply": reply}


def until(check, seconds=60):
    value = rm.wait_for(check, seconds, 0.1)
    assert value, check
    return value


@pytest.fixture
def desk(tmp_path):
    kept = os.environ.get("ASSISTANT_MODEL_EVIDENCE")
    evidence = Path(kept) / os.environ["PYTEST_CURRENT_TEST"].split("::")[-1].split(" ")[0] if kept else tmp_path / "evidence"
    with rm.cell_env(tmp_path / "env", evidence) as cell:
        value = Desk(cell)
        try:
            yield value
        finally:
            value.keep_db()


def test_messages_during_the_change_reach_one_assistant_once(desk):
    old = desk.seat()
    assert desk.model() == (0, FIRST, "")
    answered = ask(desk, "book the campsite")
    until(lambda: desk.got(old, "book the campsite"))
    desk.answer(old, "book the campsite", "Pine Ridge is booked.")
    desk.pace(6)
    unanswered = ask(desk, "what do we pack")
    until(lambda: desk.got(old, "what do we pack"))
    desk.classify(old, "what do we pack")
    change = desk.start_model(SECOND)
    until(lambda: (desk.op({"type": "assistant.model"})["change"] or {}).get("state") == "waiting")
    desk.pace(0.3)
    during = [ask(desk, f"message {n} during the change") for n in (1, 2)]
    out, err = change.communicate(timeout=300)
    desk.cell.note("changed", rc=change.returncode, out=out, err=err)
    assert change.returncode == 0 and out.strip() == f"The assistant now runs {SECOND}.", err
    new = desk.seat()
    assert desk.seats() == [(old, "closed", "handed_off"), (new, "open", None)]
    for text in ("what do we pack", "message 1 during the change", "message 2 during the change"):
        until(lambda: desk.got(new, text))
        desk.answer(new, text, f"Answer to {text}")
    first = rm_text(desk.cell.inputs(new)[0]["text"])
    assert RULES in first and "Pine Ridge is booked." in first and "what do we pack" not in first
    time.sleep(5)
    assert [desk.got(new, text) for text in ("what do we pack", "message 1 during", "message 2 during")] == [1, 1, 1]
    assert [desk.got(old, text) for text in ("book the campsite", "what do we pack", "during the change")] == [1, 1, 0]
    texts = [rm_text(item["text"]) for item in desk.cell.inputs(new)]
    order = [next(i for i, text in enumerate(texts) if part in text) for part in ("what do we pack", "message 1 during", "message 2 during")]
    assert order == sorted(order)
    finals = desk.cell.sql("SELECT reply_to_message_id, count(*) AS n FROM v2_assistant_composite_publications "
                           "GROUP BY reply_to_message_id")
    assert {row["reply_to_message_id"]: row["n"] for row in finals} == {
        m["optimistic_id"]: 1 for m in (answered, unanswered, *during)}
    assert not [r for r in desk.cell.sql("SELECT * FROM v2_assistant_composite_routes") if r["delivery_state"] == "failed"]
    # The same service, restarted, keeps the new assistant, and the check of the setup accepts it.
    desk.cell.daemon.stop(signal.SIGTERM)
    desk.cell.daemon.start()
    assert desk.seat() == new and desk.model() == (0, SECOND, "")
    checked = desk.setup("--readback")
    assert checked["activation"] == "restart_binding_verified" and checked["effective_tuple"]["model"] == "claude-opus-5-5"
    assert desk.model(SECOND) == (0, f"The assistant already runs {SECOND}.", "")
    assert desk.model(THIRD)[1] == f"The assistant now runs {THIRD}."


@pytest.mark.parametrize("choice,words", [
    ("claude/claude-nothing-1/high", "Pentacle does not know this model"),
    ("claude/claude-opus-5-5/huge", "This model does not have this effort"),
    ("nobody/claude-opus-5-5/high", "Pentacle does not know this provider"),
    ("claude-opus-5-5", "Name the model as provider/model/effort")])
def test_a_choice_that_does_not_exist_changes_nothing(desk, choice, words):
    before = desk.seat(), desk.seats()
    code, out, err = desk.model(choice)
    assert code == 1 and not out and words in err and err.endswith("Nothing was changed.")
    assert (desk.seat(), desk.seats()) == before


def test_a_start_that_fails_keeps_the_present_assistant(desk):
    old = desk.seat()
    desk.cell.set_mode("exit_at_launch")
    code, out, err = desk.model(SECOND)
    assert code == 1 and not out and err.endswith("Nothing was changed."), err
    desk.cell.set_mode("answer")
    assert desk.seat() == old and desk.model() == (0, FIRST, "")
    assert [s for s in desk.seats() if s[1] == "open"] == [(old, "open", None)]
    ask(desk, "are you still there")
    until(lambda: desk.got(old, "are you still there"))
    assert desk.model(SECOND)[1] == f"The assistant now runs {SECOND}."


def test_the_assistant_changes_its_own_model_when_it_is_asked(desk):
    old = desk.seat()
    ask(desk, "please use another model")
    until(lambda: desk.got(old, "please use another model"))
    desk.answer(old, "please use another model", "A new agent takes over with the same chat.")
    done = desk.cli(old, "assistant", "model", SECOND)
    assert done["rc"] == 0 and f"Your successor starts on {SECOND} when this turn ends." in done["stdout"], done
    until(lambda: desk.seat() != old, 90)
    until(lambda: desk.seats()[0][1] == "closed")
    assert desk.model() == (0, SECOND, "")
    # The former assistant has no say any more.
    assert desk.cli(old, "assistant", "model", THIRD)["rc"] == 1 and desk.model() == (0, SECOND, "")


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGKILL], ids=["stopped", "killed"])
def test_a_service_that_ends_during_the_change_leaves_one_assistant(desk, sig):
    old = desk.seat()
    earlier = ask(desk, "find a trail")
    until(lambda: desk.got(old, "find a trail"))
    desk.cell.set_mode("hold_ready")
    change = desk.start_model(SECOND)
    until(lambda: list(desk.cell.control.glob("*.booting")))
    later = ask(desk, "and a map")
    desk.cell.daemon.stop(sig)
    change.communicate(timeout=60)
    desk.cell.set_mode("answer")
    desk.cell.release()
    desk.cell.daemon.start()
    until(lambda: len([s for s in desk.seats() if s[1] == "open"]) == 1, 240)
    only = next(s[0] for s in desk.seats() if s[1] == "open")
    assert desk.seat() == only
    for text, message in (("find a trail", earlier), ("and a map", later)):
        wait_for_dispatch(desk, only, text, message["optimistic_id"])
        desk.answer(only, text, "Answer to " + text)
    assert len(desk.cell.sql("SELECT 1 FROM v2_assistant_composite_publications WHERE reply_to_message_id=?",
                             (later["optimistic_id"],))) == 1
    desk.cell.note("ended", old=old, only=only, seats=desk.seats())
    if only == old:
        assert desk.model(SECOND)[1] == f"The assistant now runs {SECOND}."


def wait_for_dispatch(desk, name, text, message):
    # The provider can read input before it becomes eligible for classification.
    until(lambda: desk.got(name, text) and desk.cell.sql(
        "SELECT 1 FROM v2_assistant_composite_routes WHERE input_identity=? AND delivery_state='landed'", (message,)), 120)


def reboot(desk):
    """A computer restart. Only the harness keepalive exists on the new private server."""
    cell = desk.cell
    ns = cell.namespace
    cell.daemon.stop(signal.SIGTERM, on_signal=ns.kill_server)
    ns.root.mkdir(mode=0o700, exist_ok=True)
    ns.start()
    assert ns.session_names() == [ns.keepalive]
    cell.daemon.start()


@pytest.mark.parametrize("target", [FIRST, SECOND])
def test_owner_recovers_after_computer_restart(desk, target):
    old = desk.seat()
    chat = desk.receipt["composite_stream_id"]
    opened = desk.op({"type": "thread_ledger.thread.open", "title": "Check the campsite"})
    assert opened["type"] == "thread_ledger.thread.open.ok"

    def threads():
        return desk.op({"type": "thread_ledger.thread.list"})["threads"]

    original = threads()
    assert original and original[0]["state"] == "open"
    reboot(desk)
    text = "Do I need a lantern"
    message = ask(desk, text)["optimistic_id"]
    until(lambda: desk.cell.sql("SELECT 1 FROM v2_assistant_composite_routes WHERE input_identity=? "
                                "AND error_code='assistant_awaiting_recovery'", (message,)))
    until(lambda: desk.row(old)["pane_status"] == "pane_dead")
    assert desk.model() == (0, FIRST, "")
    calls = [desk.start_model(target), desk.start_model(*target.split("/"))]
    results = [call.communicate(timeout=120) for call in calls]
    new = desk.seat()
    assert new != old and all(call.returncode == 0 for call in calls), results
    assert desk.seats() == [(old, "closed", "handed_off"), (new, "open", None)]
    assert desk.model(target)[1] == f"The assistant already runs {target}."
    wait_for_dispatch(desk, new, text, message)
    desk.answer(new, text, "Yes, pack a lantern.")
    assert desk.binding()["revision"] == 1 and threads() == original
    assert RULES in rm_text(desk.cell.inputs(new)[0]["text"])

    # The setup receipt still identifies the original setup after the first handoff.
    reboot(desk)
    assert desk.model(target)[0] == 0
    last = desk.seat()
    assert last not in (new, old) and desk.binding()["revision"] == 2
    assert desk.seats()[-2:] == [(new, "closed", "handed_off"), (last, "open", None)]
    assert desk.model() == (0, target, "") and threads() == original
    # Answered text also appears as history in the handover. Count only actual dispatches.
    assert [desk.got(name, "reply_to_message_id: " + message) for name in (old, new, last)] == [0, 1, 0]
    assert desk.cell.sql("SELECT stream_id,reply_to_message_id FROM v2_assistant_composite_publications") == [
        {"stream_id": chat, "reply_to_message_id": message}]


@pytest.mark.parametrize("point,target", [
    pytest.param("before_pane", FIRST, id="before_pane"),
    pytest.param("before_pane", SECOND, id="before-pane-change-model"),
    pytest.param("booting", FIRST, id="booting"),
    pytest.param("booting", SECOND, id="booting-change-model"),
])
def test_repeat_after_service_killed_during_recovery_start(desk, point, target):
    old = desk.seat()
    reboot(desk)
    cell = desk.cell
    text = "Check the trail"
    message = ask(desk, text)["optimistic_id"]
    until(lambda: cell.sql("SELECT 1 FROM v2_assistant_composite_routes WHERE input_identity=? "
                           "AND error_code='assistant_awaiting_recovery'", (message,)))
    starts = cell.control / "pane_starts"
    starts.touch()
    block = cell.control / "block_new_session"
    if point == "before_pane":
        block.touch()
    else:
        cell.set_mode("hold_ready")
    first = desk.start_model(FIRST)
    until(lambda: (cell.control / "new_session_blocked").exists() if point == "before_pane"
          else list(cell.control.glob("*.booting")))
    cell.daemon.stop(signal.SIGKILL)
    first.communicate(timeout=60)
    interrupted = starts.read_text().splitlines()
    assert len(interrupted) == (1 if point == "booting" else 0)
    block.unlink(missing_ok=True)
    cell.set_mode("answer")
    cell.release()
    # Hold the interrupted pane's liveness probe so the first order really arrives during adoption.
    pending, = cell.sql("SELECT session_name FROM v2_stream_reservations")
    adoption = cell.control / "block_adoption"
    adoption.write_text(pending["session_name"])
    refusal = (1, "", "The service is starting or stopping. Try again later.")
    try:
        cell.daemon.start()
        assert desk.model(target) == refusal
        assert starts.read_text().splitlines() == interrupted
    finally:
        adoption.unlink(missing_ok=True)
    # Repeat only the explicit refusal. A genuinely uncertain start needs inspection.
    for _ in range(10):
        result = desk.model(target)
        if result != refusal:
            break
        time.sleep(0.2)
    assert result[0] == 0, result
    new = desk.seat()
    assert desk.model() == (0, target, "") and desk.binding()["revision"] == 1
    assert new != old and [s[0] for s in desk.seats() if s[1] == "open"] == [new]
    wait_for_dispatch(desk, new, text, message)
    desk.answer(new, text, "The trail is open.")
    assert len(starts.read_text().splitlines()) == len(interrupted) + 1
    assert sum(desk.got(s[0], text) for s in desk.seats()) == 1
    assert cell.sql("SELECT reply_to_message_id FROM v2_assistant_composite_publications") == [
        {"reply_to_message_id": message}]
