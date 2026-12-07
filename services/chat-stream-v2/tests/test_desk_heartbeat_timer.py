from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.desk_heartbeat import Timer, activity, read_json, save_json


class Interrupted(BaseException):
    pass


class Fixture:
    now = 10_000
    busy = False
    answer = True
    action = "land"
    sent = 0
    pasted = 0
    crashes = False

    def capture(self, desk):
        return dict(desk, generation="generation", spawn_nonce="nonce", expires_at=self.now + 86400,
                    pane_pid="1")

    def paste(self, binding, beat, expected_activity, intent):
        if self.action == "refuse":
            return "target_invalid"
        intent()
        self.pasted += 1
        self.beat = beat
        if self.action == "interrupt":
            raise Interrupted
        return None

    def mail(self, path, record):
        if record["state"] == "inflight":
            return "unknown"
        if record["state"] != "intent":
            return record["state"]
        save_json(path, dict(record, state="inflight"))
        self.sent += 1
        if self.crashes:
            raise Interrupted
        save_json(path, dict(record, state="sent"))
        return "sent"

    def ping(self, current, pending, outage):
        self.request = current, pending, outage
        if not self.answer:
            raise TimeoutError
        desk = {"stream_id": "fixture:desk", "session_generation": "generation", "jsonl_path": "fixture"}
        return {"mode": "on", "idle_minutes": 60, "desk": desk,
                "accepted": [run["id"] for run in pending]}

    def timer(self, root):
        return Timer(root, clock=lambda: self.now, capture=self.capture, paste=self.paste,
                     activity=lambda binding: (1000, self.busy), mail=self.mail, ping=self.ping)


def start(tmp_path):
    f = Fixture()
    f.timer(tmp_path).run()
    return f


def test_activity_detects_busy_child_with_padded_process_start(tmp_path, monkeypatch):
    transcript = tmp_path / "transcript.jsonl"
    transcript.touch()
    modified = transcript.stat().st_mtime
    started = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(int(modified) + 1))
    monkeypatch.setattr("tools.desk_heartbeat.subprocess.check_output",
                        lambda *args, **kwargs: f"10 1 {started}    \n11 10 {started}    \n")

    assert activity({"jsonl_path": str(transcript), "pane_pid": "10"}) == (modified, True)


def test_lost_ping_retains_outcome_and_hourly_fence(tmp_path):
    f = start(tmp_path)
    f.answer = False
    assert f.timer(tmp_path).run()["outcome"] == "confirmed"
    assert "has not answered" not in f.beat
    f.now += 300
    assert f.timer(tmp_path).run()["outcome"] == "not_due"
    f.now += 3600
    f.answer = True
    assert f.timer(tmp_path).run()["outcome"] == "confirmed"
    assert "has not answered since" in f.beat
    current, pending, outage = f.request
    assert len(pending) == 1 and pending[0]["outcome"] == "confirmed"
    assert pending[0]["id"] != current["id"]
    assert outage["count"] == 2
    assert f.pasted == 2
    assert not read_json(tmp_path / "state.json")["pending"]


def test_interrupt_never_repeats_pane_input(tmp_path):
    f = start(tmp_path)
    f.action = "interrupt"
    with pytest.raises(Interrupted):
        f.timer(tmp_path).run()
    f.now += 300
    f.action = "land"
    assert f.timer(tmp_path).run()["outcome"] == "not_due"
    assert f.request[1][0]["outcome"] == "uncertain"
    f.now += 3600
    assert f.timer(tmp_path).run()["outcome"] == "not_due"
    assert f.pasted == 1


def test_mail_crash_one_submission_and_rearm(tmp_path):
    f = start(tmp_path)
    f.action = "refuse"
    f.timer(tmp_path).run()
    f.busy = True
    f.timer(tmp_path).run()
    f.busy = False
    f.timer(tmp_path).run()
    assert f.sent == 0
    f.crashes = True
    with pytest.raises(Interrupted):
        f.timer(tmp_path).run()
    f.crashes = False
    first = f.timer(tmp_path).run()["failure"]
    assert first["mail"] == "unknown" and f.sent == 1
    f.timer(tmp_path).run()
    assert f.sent == 1
    f.action = "land"
    f.timer(tmp_path).run()
    f.now += 3600
    f.action = "refuse"
    f.timer(tmp_path).run()
    second = f.timer(tmp_path).run()["failure"]
    assert second["id"] != first["id"] and second["mail"] == "sent"
    assert f.sent == 2


def test_off_caches_even_when_new_capture_fails_and_preserves_nonce(tmp_path):
    f = start(tmp_path)
    saved = read_json(tmp_path / "state.json")
    assert saved["known_nonce"]["value"] == "nonce"
    original_ping = f.ping

    def changed_nonce(desk):
        return dict(Fixture.capture(f, desk), spawn_nonce="changed")

    f.capture = changed_nonce
    f.ping = lambda *args: original_ping(*args) | {"mode": "off"}
    f.busy = True
    f.timer(tmp_path).run()
    state = read_json(tmp_path / "state.json")
    assert state["mode"] == "off" and state["binding"] is None
    assert state["known_nonce"]["value"] == "nonce"
    f.busy = False
    f.timer(tmp_path).run()
    assert f.pasted == 0
