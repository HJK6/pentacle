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
    mode = "on"
    coverage = "local"
    dispatch = None
    expires_in = 86400
    readable = True

    def __init__(self):
        self.pings = []
        self.mails = []

    def capture(self, desk):
        return dict(desk, generation="generation", spawn_nonce="nonce", expires_at=self.now + self.expires_in,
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
        self.mails.append(record)
        if self.crashes:
            raise Interrupted
        save_json(path, dict(record, state="sent"))
        return "sent"

    def ping(self, current, pending, outage):
        self.request = current, pending, outage
        self.pings.append((dict(current), [dict(row) for row in pending], outage))
        answer = self.answer.pop(0) if isinstance(self.answer, list) else self.answer
        if not answer:
            raise TimeoutError
        desk = {"stream_id": "fixture:desk", "session_generation": "generation", "jsonl_path": "fixture"}
        return {"mode": self.mode, "idle_minutes": 60, "desk": desk, "coverage": self.coverage,
                "dispatch": self.dispatch, "accepted": [run["id"] for run in pending]}

    def activity(self, binding):
        if not self.readable:
            raise OSError("pane_process_gone")
        return 1000, self.busy

    def timer(self, root):
        return Timer(root, clock=lambda: self.now, capture=self.capture, paste=self.paste,
                     activity=self.activity, mail=self.mail, ping=self.ping)


def failure(f, root):
    """The latest incident receipt from one tick; a sent run is never changed afterwards."""
    f.timer(root).run()
    rows = [row for row in read_json(root / "state.json")["pending"].values() if row.get("failure")]
    assert all(row["reason"] == "incident" for row in rows)
    return rows[-1]["failure"] if rows else None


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
    with pytest.raises(ValueError, match="pane_process_changed"):
        activity({"jsonl_path": str(transcript), "pane_pid": "10", "pane_started_at": "other"})


def test_lost_ping_retains_outcome_and_hourly_fence(tmp_path):
    f = start(tmp_path)
    # The tick's own reply confirms on, then the receipt for the paste is lost.
    f.answer = [True, False]
    assert f.timer(tmp_path).run()["outcome"] == "confirmed"
    assert "has not answered" not in f.beat
    f.now += 300
    f.answer = False
    assert f.timer(tmp_path).run()["outcome"] == "not_due"
    f.now += 3600
    run = f.timer(tmp_path).run()
    assert run["reason"] == "mode_unconfirmed" and f.pasted == 1
    f.answer = True
    f.now += 300
    assert f.timer(tmp_path).run()["outcome"] == "confirmed"
    first, second = f.pings[-2:]
    assert first[0]["reason"] == "mode_unconfirmed" and first[2]["count"] == 3
    landed, incident = first[1]
    assert landed["outcome"] == "confirmed"
    assert incident["reason"] == "incident" and incident["failure"]["reason"] == "daemon_unreachable"
    assert incident["failure"]["mail"] == "sent" and f.sent == 1
    assert second[0]["outcome"] == "confirmed" and second[2] is None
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
    first = failure(f, tmp_path)
    assert first["mail"] == "unknown" and f.sent == 1
    f.timer(tmp_path).run()
    assert f.sent == 1
    f.action = "land"
    f.timer(tmp_path).run()
    f.now += 3600
    f.action = "refuse"
    f.timer(tmp_path).run()
    second = failure(f, tmp_path)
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


def test_cutover_to_passive_never_pastes_from_a_cached_on(tmp_path):
    for first_ping in (True, False):
        root = tmp_path / str(first_ping)
        root.mkdir()
        f = start(root)
        assert read_json(root / "state.json")["mode"] == "on"
        # The operator sets passive between ticks; this tick's paste is due under the cached on.
        f.mode = "passive"
        f.answer = first_ping
        run = f.timer(root).run()
        assert run["reason"] == "mode_unconfirmed" and f.pasted == 0
        f.answer = True
        f.now += 300
        # After a failed first ping the cached on still asks; the reply says passive.
        assert f.timer(root).run()["reason"] == ("healthy" if first_ping else "mode_unconfirmed")
        for _ in range(12):
            f.now += 300
            assert f.timer(root).run()["reason"] == "healthy"
        assert f.pasted == 0 and f.sent == 0


def test_seeded_on_waits_for_the_daemon_before_any_paste(tmp_path):
    f = Fixture()
    timer = f.timer(tmp_path)
    timer.refresh({"stream_id": "fixture:desk", "session_generation": "generation", "jsonl_path": "fixture"})
    timer.state.update(mode="on", seed_until=f.now + 86400, last_activity=1000)
    timer.save()
    f.answer = False
    assert f.timer(tmp_path).run()["reason"] == "mode_unconfirmed" and f.pasted == 0
    f.now += 300
    f.answer = True
    assert f.timer(tmp_path).run()["outcome"] == "confirmed" and f.pasted == 1


def test_paste_tick_records_the_check_then_the_paste_and_keeps_old_receipts(tmp_path):
    f = start(tmp_path)
    f.answer = [True, False]
    f.timer(tmp_path).run()
    lost = f.pings[-1][0]
    f.now += 3600
    f.answer = True
    f.timer(tmp_path).run()
    check, paste = f.pings[-2:]
    assert check[0]["reason"] == "mode_unconfirmed" and check[0]["outcome"] == "not_due"
    assert [row["id"] for row in check[1]] == [lost["id"]]
    assert paste[0]["outcome"] == "confirmed" and paste[0]["id"] not in {check[0]["id"], lost["id"]}
    assert not read_json(tmp_path / "state.json")["pending"]


def test_passive_idle_hour_is_quiet_and_two_failed_checks_mail_once(tmp_path):
    f = start(tmp_path)
    f.mode = "passive"
    f.timer(tmp_path).run()
    for _ in range(12):
        f.now += 300
        assert f.timer(tmp_path).run()["reason"] == "healthy"
    f.readable = False
    f.now += 300
    assert f.timer(tmp_path).run()["reason"] == "target_invalid" and f.sent == 0
    f.now += 300
    incident = failure(f, tmp_path)
    assert incident["reason"] == "target_invalid" and incident["mail"] == "sent"
    for _ in range(3):
        f.now += 300
        f.timer(tmp_path).run()
    assert f.sent == 1 and f.pasted == 0
    f.readable = True
    f.now += 300
    f.timer(tmp_path).run()
    f.expires_in = 0
    f.now += 300
    f.timer(tmp_path).run()
    f.now += 300
    assert f.timer(tmp_path).run()["reason"] == "binding_expired" and f.sent == 1
    f.now += 300
    assert failure(f, tmp_path)["reason"] == "binding_expired"
    assert f.sent == 2


def test_one_failed_check_between_healthy_ones_is_quiet(tmp_path):
    f = start(tmp_path)
    f.mode = "passive"
    f.timer(tmp_path).run()
    for readable in (False, True, False, True):
        f.readable = readable
        f.now += 300
        f.timer(tmp_path).run()
    assert f.sent == 0


def test_remote_desk_is_unknown_coverage_not_an_outage(tmp_path):
    f = start(tmp_path)
    f.mode = "passive"
    f.coverage = "remote"
    f.timer(tmp_path).run()
    for _ in range(4):
        f.now += 300
        assert f.timer(tmp_path).run()["reason"] == "coverage_unknown"
    assert f.sent == 0 and f.pasted == 0


def test_two_missed_daemon_pings_mail_once_per_outage(tmp_path):
    f = start(tmp_path)
    f.mode = "passive"
    f.timer(tmp_path).run()
    f.answer = False
    f.now += 300
    f.timer(tmp_path).run()
    assert f.sent == 0
    for _ in range(4):
        f.now += 300
        f.timer(tmp_path).run()
    assert f.sent == 1 and f.pasted == 0
    assert "daemon is not answering" in f.mails[0]["headline"]
    f.answer = True
    f.now += 300
    f.timer(tmp_path).run()
    assert read_json(tmp_path / "state.json")["outage_episode"] is None
    f.answer = False
    for _ in range(2):
        f.now += 300
        f.timer(tmp_path).run()
    assert f.sent == 2
    assert len({mail["episode"] for mail in f.mails}) == 2


def test_outage_mail_survives_a_crash_without_a_second_send(tmp_path):
    f = start(tmp_path)
    f.mode = "passive"
    f.timer(tmp_path).run()
    f.answer = False
    f.now += 300
    f.timer(tmp_path).run()
    f.crashes = True
    f.now += 300
    with pytest.raises(Interrupted):
        f.timer(tmp_path).run()
    f.crashes = False
    for _ in range(2):
        f.now += 300
        f.timer(tmp_path).run()
    assert f.sent == 1


def test_overlapping_binding_failure_during_outage_sends_one_mail(tmp_path):
    f = start(tmp_path)
    f.mode = "passive"
    f.timer(tmp_path).run()
    f.answer = False
    f.readable = False
    for _ in range(4):
        f.now += 300
        f.timer(tmp_path).run()
    assert f.sent == 1 and f.mails[0]["reason"] == "daemon_unreachable"


def test_unanswered_dispatch_mails_once_after_fifteen_quiet_minutes(tmp_path):
    f = start(tmp_path)
    f.mode = "passive"
    f.dispatch = {"id": "dispatch-1", "delivered_at": f.now}
    f.timer(tmp_path).run()
    f.now += 600
    f.timer(tmp_path).run()
    assert f.sent == 0
    f.busy = True
    f.now += 300
    f.timer(tmp_path).run()
    assert f.sent == 0
    f.busy = False
    f.now += 300
    f.timer(tmp_path).run()
    assert f.sent == 1 and "operator message" in f.mails[0]["headline"]
    for _ in range(3):
        f.now += 300
        f.timer(tmp_path).run()
    # A replaced state file still finds the durable mail for the same dispatch.
    state = read_json(tmp_path / "state.json")
    state["dispatch_episode"] = None
    save_json(tmp_path / "state.json", state)
    f.now += 300
    f.timer(tmp_path).run()
    assert f.sent == 1
    receipts = [row for _, pending, _ in f.pings for row in pending if row.get("failure")]
    assert {row["failure"]["reason"] for row in receipts} == {"dispatch_unanswered"}
    assert all(row["reason"] == "incident" for row in receipts)
    f.dispatch = None
    f.now += 300
    f.timer(tmp_path).run()
    assert read_json(tmp_path / "state.json")["dispatch_episode"] is None
    f.dispatch = {"id": "dispatch-2", "delivered_at": f.now - 900}
    f.now += 300
    f.timer(tmp_path).run()
    assert f.sent == 2


def test_off_and_on_modes_never_mail_a_dispatch_in_off(tmp_path):
    f = start(tmp_path)
    f.mode = "off"
    f.dispatch = {"id": "dispatch-1", "delivered_at": f.now - 3600}
    for _ in range(3):
        f.now += 300
        f.timer(tmp_path).run()
    assert f.sent == 0 and f.pasted == 0


def passive_start(tmp_path):
    f = start(tmp_path)
    f.mode = "passive"
    f.timer(tmp_path).run()
    return f


def step(f, root, steps=1):
    for _ in range(steps):
        f.now += 300
        f.timer(root).run()


@pytest.mark.parametrize("change", ["remote", "off"])
def test_a_fresh_remote_or_off_reply_cancels_a_stale_binding_failure(tmp_path, change):
    f = passive_start(tmp_path)
    f.readable = False
    step(f, tmp_path)
    if change == "remote":
        f.coverage = "remote"
    else:
        f.mode = "off"
    step(f, tmp_path, 3)
    assert f.sent == 0 and read_json(tmp_path / "state.json")["episode"] is None


def test_a_binding_failure_then_missed_pings_mail_only_the_outage(tmp_path):
    f = passive_start(tmp_path)
    f.readable = False
    step(f, tmp_path)
    f.answer = False
    step(f, tmp_path, 3)
    assert f.sent == 1 and f.mails[0]["reason"] == "daemon_unreachable"


def test_a_mailed_binding_failure_absorbs_a_later_outage(tmp_path):
    f = passive_start(tmp_path)
    f.readable = False
    step(f, tmp_path, 2)
    assert f.sent == 1 and f.mails[0]["reason"] == "target_invalid"
    f.answer = False
    step(f, tmp_path, 4)
    assert f.sent == 1


def test_an_outage_after_the_desk_recovers_is_still_mailed(tmp_path):
    f = passive_start(tmp_path)
    f.readable = False
    step(f, tmp_path, 2)
    f.readable = True
    f.answer = False
    step(f, tmp_path, 3)
    assert [mail["reason"] for mail in f.mails] == ["target_invalid", "daemon_unreachable"]


def test_a_desk_that_recovers_after_an_outage_mail_can_mail_a_new_failure(tmp_path):
    f = passive_start(tmp_path)
    f.answer = False
    step(f, tmp_path, 2)
    f.answer = True
    f.readable = False
    step(f, tmp_path, 2)
    assert [mail["reason"] for mail in f.mails] == ["daemon_unreachable", "target_invalid"]


def test_a_remote_desk_with_an_unanswered_dispatch_is_unknown_not_mailed(tmp_path):
    f = passive_start(tmp_path)
    f.coverage = "remote"
    f.dispatch = {"id": "dispatch-1", "delivered_at": f.now}
    step(f, tmp_path, 6)
    assert f.sent == 0


def test_a_stale_local_desk_with_an_unanswered_dispatch_mails_once(tmp_path):
    f = passive_start(tmp_path)
    f.dispatch = {"id": "dispatch-1", "delivered_at": f.now}
    f.readable = False
    step(f, tmp_path, 6)
    assert [mail["reason"] for mail in f.mails] == ["target_invalid"]
    f.readable = True
    step(f, tmp_path)
    # Once the desk answers checks again, the still-unanswered dispatch is its own case.
    assert [mail["reason"] for mail in f.mails] == ["target_invalid", "dispatch_unanswered"]
    assert f.mails[1]["stream"] == "fixture:desk"


@pytest.mark.parametrize("result", ["mail_unavailable", "failed"])
def test_a_desk_mail_that_did_not_go_never_hides_a_later_outage(tmp_path, result):
    f = passive_start(tmp_path)
    original = f.mail
    f.mail = lambda path, record: result
    f.readable = False
    step(f, tmp_path, 2)
    f.mail = original
    f.answer = False
    step(f, tmp_path, 3)
    assert [mail["reason"] for mail in f.mails] == ["daemon_unreachable"]


def test_an_uncertain_desk_mail_still_absorbs_the_outage(tmp_path):
    f = passive_start(tmp_path)
    f.readable = False
    f.crashes = True
    step(f, tmp_path)
    with pytest.raises(Interrupted):
        step(f, tmp_path)
    f.crashes = False
    step(f, tmp_path)
    assert read_json(tmp_path / "state.json")["episode"]["reported"] == "unknown"
    f.answer = False
    step(f, tmp_path, 3)
    assert f.sent == 1


@pytest.mark.parametrize("mode, busy", [("on", False), ("on", True), ("passive", True)])
def test_choice_wait_alarms_once_after_five_minutes(tmp_path, mode, busy):
    f = start(tmp_path)
    f.mode = mode
    f.busy = busy
    ping = f.ping
    f.ping = lambda *args: {**ping(*args), "choice_wait": {"id": "route-1", "since": 10000}}
    f.now = 10299
    f.timer(tmp_path).run()
    assert not f.mails
    f.now += 1
    f.timer(tmp_path).run()
    assert [mail["reason"] for mail in f.mails] == ["choice_wait"]
    f.now += 600
    f.timer(tmp_path).run()
    assert len(f.mails) == 1 and not f.pasted
    assert any(row.get("failure", {}).get("reason") == "choice_wait"
               for _, pending, _ in f.pings for row in pending)
    f.ping = ping
    f.timer(tmp_path).run()
    assert not read_json(tmp_path / "state.json").get("choice_episode")


def test_choice_alarm_uses_operator_mail_without_message_data(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from tools.desk_heartbeat import Checker

    outbox = []

    class Mail:
        def __init__(self, config, root, **kwargs):
            self.save = kwargs["save"]

        def attempt_send(self, path, record, *args):
            outbox.append(dict(record))
            record["state"] = "sent"
            self.save(path, record)

    config = tmp_path / "checker.json"
    save_json(config, {"operator_address": "operator@example.invalid"})
    checker = Checker({"checker_config": str(config), "local_host": "fixture"}, tmp_path)
    monkeypatch.setattr(checker, "modules", lambda group: None)
    monkeypatch.setitem(sys.modules, "mail", SimpleNamespace(validate=lambda value: value, Mail=Mail))
    f = start(tmp_path)
    f.mail = checker.mail
    f.busy = True
    ping = f.ping
    wait = {"id": "private-route", "since": f.now - 301, "text": "private-message"}
    f.ping = lambda *args: {**ping(*args), "choice_wait": wait}
    for _ in range(2):
        f.timer(tmp_path).run()
    assert len(outbox) == 1 and not f.pasted
    assert outbox[0]["to"] == "operator@example.invalid"
    assert "choice" in outbox[0]["subject"] and "queued" in outbox[0]["body"]
    assert "private-" not in str(outbox)
