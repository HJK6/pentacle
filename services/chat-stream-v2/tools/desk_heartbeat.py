#!/usr/bin/env python3
"""Outside-the-daemon desk heartbeat. Run once under the launch agent."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5


LOG = logging.getLogger("heartbeat")
COOLDOWN = 3600
MAX_PENDING_PER_PING = 24
# Each ping tells the daemon which modes this timer honors; passive is refused until it sees this.
TIMER = {"version": 2, "modes": ["on", "off", "passive"]}
SUPERVISED = ("on", "passive")
OUTAGE_PINGS = 2
DISPATCH_STALL_S = 900
CHOICE_WAIT_S = 300


def read_json(path, default=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return default
    with os.fdopen(fd) as file:
        st = os.fstat(file.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("insecure_heartbeat_file")
        return json.load(file)


def save_json(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(data, file, separators=(",", ":"), allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds")


def beat_text(run, idle, outage):
    text = (
        f"HEARTBEAT {utc(run['at'])} [{run['id'][-8:]}]. This seat has been quiet for {idle} minutes. Check in:\n"
        "  agent-orch work unattended\n"
        "  agent-orch work owed\n"
        "  agent-orch prompt list\n"
        "Act only on something late, stuck or owed. Daemon-dependent results that cannot be read "
        'are unknown. If nothing needs you, answer "beat ok" here and send nothing else.'
    )
    if outage:
        text += f"\nThe daemon has not answered since {utc(outage['since'])}."
    return text


class Timer:
    def __init__(self, root, *, clock, capture, paste, activity, mail, ping):
        self.path = root / "state.json"
        self.root = root
        self.now = clock()
        self.capture, self.paste = capture, paste
        self.activity, self.mail, self.ping = activity, mail, ping
        self.state = read_json(self.path, {})
        self.state.setdefault("pending", {})
        self.state.setdefault("mode", "off")
        self.state.setdefault("idle_minutes", 60)

    def save(self):
        save_json(self.path, self.state)

    def refresh(self, desk):
        self.state["binding"] = None
        if desk is None:
            return
        try:
            captured = self.capture(desk)
        except (OSError, ValueError, ImportError, KeyError, subprocess.SubprocessError):
            LOG.info("heartbeat binding_refresh_refused")
            return
        generation = captured["generation"]
        previous = self.state.get("known_nonce") or {}
        if previous.get("generation") == generation and previous["value"] != captured["spawn_nonce"]:
            LOG.info("heartbeat binding_nonce_changed")
            return
        self.state["known_nonce"] = {"generation": generation, "value": captured["spawn_nonce"]}
        self.state["binding"] = captured
        self.state["last_stream"] = captured["stream_id"]

    def recover(self):
        attempt = self.state.pop("attempt", None)
        if attempt is not None:
            self.finish_attempt(attempt["run"], attempt, "uncertain")
            if (episode := self.state.get("episode")) and not episode["qualified"]:
                self.state["episode"] = None
            self.save()

    def finish_attempt(self, run, attempt, outcome):
        run.update(outcome=outcome, reason="readback_unknown" if outcome == "uncertain" else "landed")
        self.state["cooldown_at"] = run["at"]
        self.state["uncertain"] = attempt if outcome == "uncertain" else None
        self.state["pending"][run["id"]] = run.copy()
        self.state.pop("attempt", None)

    def passive(self, run):
        """Check the local desk binding without pane input. A remote desk is unknown, never dead."""
        if self.state.get("last_stream"):
            run["stream"] = self.state["last_stream"]
        if self.state.get("coverage") == "remote":
            return "coverage_unknown"
        binding = self.state.get("binding")
        current = None
        if binding is not None:
            run["stream"] = binding["stream_id"]
            try:
                current, _ = self.activity(binding)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        if current is None:
            run["outcome"] = "refused"
            return "target_invalid"
        self.state["last_activity"] = current
        if self.now >= binding["expires_at"]:
            run["outcome"] = "refused"
            return "binding_expired"
        return "healthy"

    def decide(self, run, confirmed):
        seed_until = self.state.get("seed_until")
        if seed_until is not None and self.now >= seed_until:
            LOG.info("heartbeat initial_binding_expired")
            self.state.update(mode="off", seed_until=None, binding=None)
        if self.state["mode"] == "passive":
            return self.passive(run)
        if self.state["mode"] != "on":
            return "off"
        if self.now - self.state.get("cooldown_at", -COOLDOWN) < COOLDOWN:
            return "cooldown"

        if self.state.get("last_stream"):
            run["stream"] = self.state["last_stream"]
        binding = self.state.get("binding")
        observed = self.state.get("last_activity")
        busy = False
        current = None
        if binding is not None:
            run["stream"] = binding["stream_id"]
            try:
                current, busy = self.activity(binding)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            if current is not None:
                self.state["last_activity"] = observed = current
        if observed is None or self.now - observed < self.state["idle_minutes"] * 60:
            return "active_or_unknown"
        if busy:
            return "busy"
        if binding is None or current is None:
            run["outcome"] = "refused"
            return "target_invalid"
        if self.now >= binding["expires_at"]:
            run["outcome"] = "refused"
            return "binding_expired"
        uncertain = self.state.get("uncertain")
        if uncertain and uncertain["generation"] == binding["generation"] and current <= uncertain["activity"]:
            return "previous_input_unknown"
        # A cached or seeded on is never enough: pane input needs this tick's daemon reply.
        if not confirmed:
            return "mode_unconfirmed"

        attempt = {"run": run.copy(), "generation": binding["generation"], "activity": current}

        def intent():
            self.state["attempt"] = attempt
            self.save()

        beat = beat_text(run, max(0, int((self.now - current) // 60)), self.state.get("outage"))
        refusal = self.paste(binding, beat, current, intent)
        if refusal == "active_or_unknown":
            return refusal
        if refusal is None:
            self.finish_attempt(run, attempt, "confirmed")
            return "landed"
        if "attempt" in self.state:
            self.finish_attempt(run, attempt, "uncertain")
            return "readback_unknown"
        run["outcome"] = "refused"
        return refusal

    def report_incident(self, run, episode, status):
        if episode.get("reported") == status:
            return
        episode["version"] = episode.get("version", 0) + 1
        episode["reported"] = status
        run["failure"] = {name: episode[name] for name in ("id", "first_at", "reason", "version", "stream")}
        run["failure"]["mail"] = status
        self.state["pending"][run["id"]] = run.copy()
        self.save()

    def alert(self, run, reply):
        """Judge a sent run against this tick's reply; a stale mode, desk or coverage never mails."""
        episode = self.state.get("episode")
        outcome = run["outcome"]
        # A landed beat or a healthy passive check proves recovery.
        if outcome == "confirmed" or run["reason"] == "healthy" or (
                outcome != "refused" and episode and not episode["qualified"]):
            self.state["episode"] = None
            return
        if reply is None:
            return
        if self.state["mode"] not in SUPERVISED or self.state.get("coverage") == "remote" or (
                outcome == "refused" and self.state["mode"] == "passive" and self.passive({}) == "healthy"):
            self.state["episode"] = None
            return
        if outcome == "refused" and episode is None:
            self.state["episode"] = {"id": str(uuid4()), "first_at": run["at"], "reason": run["reason"],
                                     "stream": run.get("stream"), "qualified": False}
            return
        if episode is None:
            return
        if not episode["qualified"]:
            episode["qualified"] = True
            self.report_incident(self.carrier(run), episode, "intent")
        fields = {"headline": "{label}'s desk failed its passive heartbeat check",
                  "detail": "A passive heartbeat check could not verify the local desk pane."
                  } if self.state["mode"] == "passive" else {}
        if (status := self.outside_mail(episode, send=outcome == "refused", **fields)) is not None:
            self.report_incident(self.carrier(run), episode, status)

    def carrier(self, run):
        """A neutral receipt for an incident; a run already sent to the daemon is never changed."""
        return {"id": str(uuid4()), "at": self.now, "outcome": "not_due", "reason": "incident",
                "stream": run.get("stream")}

    def outside_mail(self, episode, *, send=True, **fields):
        """Send at most one mail per episode, durable across restarts; return its state."""
        path = self.root / ("mail-" + episode["id"] + ".json")
        record = read_json(path, {"state": "intent", "tries": 0, "episode": episode["id"],
                                 "first_at": episode["first_at"], "reason": episode["reason"],
                                 "stream": episode["stream"], **fields})
        if record["state"] == "inflight":
            record["state"] = "unknown"
            save_json(path, record)
        if record["state"] != "intent":
            return record["state"]
        if not send:
            return None
        try:
            return self.mail(path, record)
        except (OSError, ValueError, ImportError, KeyError):
            return "mail_unavailable"

    def outage_alert(self, run):
        """Mail once when the daemon misses consecutive pings; there is no pane input to fall back on."""
        outage = self.state["outage"]
        if outage["count"] < OUTAGE_PINGS or self.state["mode"] not in SUPERVISED:
            return
        # An open desk incident whose mail was sent, or may have been, can be this same outage.
        if (desk := self.state.get("episode")) and desk.get("reported") in ("sent", "unknown"):
            return
        episode = self.state.get("outage_episode")
        if episode is None:
            episode = {"id": str(uuid4()), "first_at": outage["since"], "reason": "daemon_unreachable",
                       "stream": self.state.get("last_stream")}
            self.state["outage_episode"] = episode
            self.save()
        status = self.outside_mail(episode, headline="{label}'s daemon is not answering the heartbeat",
                                   detail=f"The local daemon has not answered since {utc(outage['since'])}.")
        self.report_incident(self.carrier(run), episode, status)

    def choice_alert(self, run, wait):
        """An open list can block a busy desk too. Warn the operator outside the pane."""
        binding = self.state.get("binding")
        if (not wait or not binding or self.state["mode"] not in SUPERVISED
                or self.state.get("coverage") != "local" or self.now - wait["since"] < CHOICE_WAIT_S):
            self.state.pop("choice_episode", None)
            return
        identity = str(uuid5(NAMESPACE_URL, "pentacle-heartbeat-choice:" + wait["id"]))
        episode = self.state.get("choice_episode")
        if not episode or episode["id"] != identity:
            episode = {"id": identity, "first_at": wait["since"], "reason": "choice_wait",
                       "stream": binding["stream_id"]}
            self.state["choice_episode"] = episode
        status = self.outside_mail(episode, headline="A choice is holding a message for {label}",
                                   detail=f"A message has been queued since {utc(wait['since'])}. Check the open choice.")
        self.report_incident(self.carrier(run), episode, status)

    def dispatch_alert(self, run, dispatch):
        """Mail once when an operator dispatch stays unanswered while the desk shows no work."""
        if (dispatch is None or self.state["mode"] not in SUPERVISED
                or self.state.get("coverage") != "local"):
            self.state["dispatch_episode"] = None
            return
        episode = self.state.get("dispatch_episode")
        if episode is not None and episode["dispatch"] != dispatch["id"]:
            episode = self.state["dispatch_episode"] = None
        # A desk incident explains the silence; only a supervised, reachable desk is judged here.
        binding = self.state.get("binding")
        if (self.now - dispatch["delivered_at"] < DISPATCH_STALL_S or binding is None
                or run["outcome"] == "refused" or self.state.get("episode")):
            return
        try:
            if self.activity(binding)[1]:
                return
        except (OSError, ValueError, subprocess.SubprocessError):
            return
        if episode is None:
            episode = {"id": str(uuid5(NAMESPACE_URL, "pentacle-heartbeat-dispatch:" + dispatch["id"])),
                       "first_at": dispatch["delivered_at"], "reason": "dispatch_unanswered",
                       "stream": binding["stream_id"], "dispatch": dispatch["id"]}
            self.state["dispatch_episode"] = episode
        status = self.outside_mail(episode, headline="{label} has not answered an operator message",
                                   detail=(f"Dispatch {dispatch['id']} was delivered at "
                                           f"{utc(dispatch['delivered_at'])} and has no acknowledgment."))
        self.report_incident(self.carrier(run), episode, status)

    def deliver(self, run):
        pending = [row for identity, row in self.state["pending"].items() if identity != run["id"]]
        try:
            reply = self.ping(run, pending[:MAX_PENDING_PER_PING], self.state.get("outage"))
        except (TimeoutError, OSError, ValueError):
            outage = self.state.get("outage") or {"since": self.now, "count": 0}
            outage["count"] += 1
            self.state["outage"] = outage
            LOG.info("heartbeat ping_failed")
            self.save()
            return None
        self.state.update(outage=None, outage_episode=None)
        if reply is not None:
            for identity in [*reply["accepted"], run["id"]]:
                self.state["pending"].pop(identity, None)
            self.state.update(mode=reply["mode"], idle_minutes=reply["idle_minutes"],
                              coverage=reply.get("coverage"), seed_until=None, binding=None)
            self.save()
            self.refresh(reply["desk"])
        self.save()
        return reply

    def tick(self, confirmed):
        run = {"id": str(uuid4()), "at": self.now, "outcome": "not_due"}
        run["reason"] = self.decide(run, confirmed)
        self.save()
        reply = self.deliver(run)
        if run["reason"] != "mode_unconfirmed":
            self.alert(run, reply)
        if reply is None:
            self.outage_alert(run)
        self.save()
        return run, reply

    def run(self):
        self.recover()
        run, reply = self.tick(confirmed=False)
        # An idle pane with an open choice cannot take a heartbeat either.
        if (run["reason"] == "mode_unconfirmed" and reply is not None
                and self.state["mode"] == "on" and not reply.get("choice_wait")):
            run, reply = self.tick(confirmed=True)
        if reply is not None:
            self.choice_alert(run, reply.get("choice_wait"))
            self.dispatch_alert(run, reply.get("dispatch"))
            self.save()
        LOG.info("heartbeat outcome=%s reason=%s", run["outcome"], run["reason"])
        return run


def activity(binding):
    st = Path(binding["jsonl_path"]).stat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("transcript_not_regular")
    rows = subprocess.check_output(["ps", "-axo", "pid=,ppid=,lstart="], text=True, timeout=3,
                                   env={**os.environ, "LC_ALL": "C"})
    children = {}
    process_ids = set()
    for line in rows.splitlines():
        pid, parent, started = line.split(maxsplit=2)
        if pid == str(binding["pane_pid"]) and binding.get("pane_started_at"):
            if started.split() != str(binding["pane_started_at"]).split():
                raise ValueError("pane_process_changed")
        process_ids.add(pid)
        children.setdefault(parent, []).append((pid, started))
    pid = str(binding["pane_pid"])
    if pid not in process_ids:
        raise ValueError("pane_process_gone")
    waiting = list(children.get(pid, ()))
    for pid, started in waiting:
        # ps truncates the process start time to the second.
        if time.mktime(time.strptime(started.strip(), "%a %b %d %H:%M:%S %Y")) >= int(st.st_mtime):
            return st.st_mtime, True
        waiting.extend(children.get(pid, ()))
    return st.st_mtime, False


def agent_stopped(database, stream_id):
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=2)) as conn:
        return conn.execute("SELECT 1 FROM v2_routing_integrity WHERE stream_id=? AND stop_cause IS NOT NULL "
                            "AND lifted_at IS NULL", (stream_id,)).fetchone() is not None


class Checker:
    def __init__(self, config, root):
        self.config = config
        self.root = root

    def modules(self, group):
        paths = [Path(path) for path in self.config[group + "_pins"]]
        required = {"mail.py"} if group == "mail" else {
            "mail.py", "delivery.py", "cache_desk.py", "checker_engine.py", "tmux_transport.py",
        }
        if not required.issubset(path.name for path in paths):
            raise DependencyUnavailable("checker_pin_missing")
        for path in paths:
            if hashlib.sha256(path.read_bytes()).hexdigest() != self.config[group + "_pins"][str(path)]:
                raise DependencyUnavailable("checker_dependency_changed")
        for parent in dict.fromkeys(str(path.parent) for path in paths):
            if parent not in sys.path:
                sys.path.insert(0, parent)

    def capture(self, desk):
        if desk["host"] != self.config["local_host"]:
            raise ValueError("nonlocal_desk")
        self.modules("paste")
        binding = importlib.import_module("cache_desk").capture(
            desk, self.config["tmux_bin"], self.config.get("tmux_socket"), self.config["authority"])
        return binding | {"jsonl_path": desk["jsonl_path"]}

    def paste(self, binding, beat, expected_activity, intent):
        async def perform():
            self.modules("paste")
            delivery = importlib.import_module("delivery")
            path = self.root / "binding.json"
            save_json(path, binding)
            native = delivery.NativeWake({
                "desk_binding": str(path), "desk_transport": None, "mode": "live",
                "desk_generation": binding["generation"], "desk_stream_id": binding["stream_id"],
                "tmux_bin": self.config["tmux_bin"],
            })
            event = {"episode_id": "heartbeat", "active": {"cause": "heartbeat", "boot_id": ""},
                     "evidence": {}, "evidence_path": ""}
            tmux, _, _, _, validate = await native.send(event, "heartbeat")
            base = tmux.run
            name = binding["session_name"]
            marker = "[" + beat.splitlines()[0].split(" [", 1)[1].split("]", 1)[0] + "]"
            before = await tmux.capture_checked(name, timeout=2)
            def refuse_stopped():
                # Another program cannot share the service's lock, so it reads the stop directly before each key.
                if agent_stopped(self.config["sessions_db"], binding["stream_id"]):
                    raise AgentStopped

            async def checked(*args, **kwargs):
                if args[0] in ("paste-buffer", "send-keys"):
                    await validate()
                    if args[0] == "paste-buffer":
                        current, busy = activity(binding)
                        if busy or current != expected_activity:
                            raise ActivityChanged
                        await validate()
                        refuse_stopped()
                        intent()
                    refuse_stopped()
                return await base(*args, **kwargs)

            tmux.run = checked
            await tmux.paste(name, beat, reject_mode=True)
            await validate()
            after = await tmux.capture_checked(name, timeout=2)
            return None if marker not in before and marker in after else "readback_unknown"

        try:
            return asyncio.run(perform())
        except ActivityChanged:
            return "active_or_unknown"
        except AgentStopped:
            return "agent_stopped"
        except (OSError, ImportError, KeyError, DependencyUnavailable):
            return "dependency_changed"
        except Exception:
            return "target_invalid"

    def mail(self, path, record):
        self.modules("mail")
        sender_module = importlib.import_module("mail")
        config = sender_module.validate(read_json(Path(self.config["checker_config"])))
        if config is None:
            return "mail_unavailable"
        proof = self.config.get("proof", False)
        recipient = config[self.config["proof_address_field"] if proof else "operator_address"]
        if proof and recipient == config["operator_address"]:
            raise ValueError("proof_recipient_is_production")
        label = self.config.get("assistant_label", "Desk")
        digest = hashlib.sha256(recipient.encode()).hexdigest()
        if record.get("recipient_digest", digest) != digest:
            return "mail_unavailable"
        record.setdefault("recipient_digest", digest)
        record.setdefault("message_id", f"<heartbeat-{record['episode']}@pentacle.invalid>")
        headline = record.get("headline", "{label} heartbeat could not reach {label}'s pane")
        record.setdefault("subject", ("[HEARTBEAT PROOF] " if proof else "") + headline.format(label=label))
        record.setdefault("body", (
            record.get("detail", f"A {label} heartbeat could not be pasted.")
            + f" Host: {self.config['local_host']}.\n"
            f"Desk seat: {record['stream'] or 'unknown'}. First failed run: {utc(record['first_at'])}.\n"
            f"Reason: {record['reason']}."
        ))
        save_json(path, record)
        event = {"episode_id": record["episode"]}

        def save_outbox(destination, value):
            save_json(destination, {key: val for key, val in value.items() if key != "to"})

        sender = sender_module.Mail(config, self.root, clock=time, read=read_json,
                                    save=save_outbox, mkdir=lambda p: p.mkdir(mode=0o700, exist_ok=True))
        record["to"] = recipient
        sender.attempt_send(path, record, record, event)
        return record["state"]


class ActivityChanged(Exception):
    pass


class AgentStopped(Exception):
    pass


class DependencyUnavailable(ValueError):
    pass


def ping_loopback(url, current, pending, outage, *, timer=TIMER):
    from websockets.asyncio.client import connect

    endpoint = urlsplit(url)
    if endpoint.scheme != "ws" or not ipaddress.ip_address(endpoint.hostname).is_loopback:
        raise ValueError("native_loopback_required")

    async def call():
        async with asyncio.timeout(10):
            async with connect(url, proxy=None, close_timeout=0.1) as conn:
                await conn.send(json.dumps({"type": "heartbeat.ping", "request_id": current["id"],
                                            "current": current, "pending": pending, "outage": outage,
                                            "timer": timer}))
                while True:
                    reply = json.loads(await conn.recv())
                    if reply.get("request_id") == current["id"]:
                        if reply.get("type") == "heartbeat.ping.ok":
                            return reply
                        if reply.get("error_code") == "unsupported_in_v2":
                            return None
                        raise ValueError("heartbeat_ping_refused")

    from websockets.exceptions import WebSocketException
    try:
        return asyncio.run(call())
    except WebSocketException as exc:
        raise OSError("heartbeat_ping_unreachable") from exc


def observe(port):
    """One scheduled observation. Never open the active timer's state or delivery adapters."""
    url = f"ws://127.0.0.1:{port}"

    def report(reason, stream=None):
        current = {"id": str(uuid4()), "at": time.time(), "stream": stream,
                   "outcome": "refused" if reason == "target_invalid" else "not_due", "reason": reason}
        return ping_loopback(url, current, [], None, timer={"version": 2, "modes": ["off", "passive"]})

    reply = report("mode_unconfirmed")
    if not reply or reply.get("mode") not in SUPERVISED or reply.get("coverage") != "local":
        return
    desk = reply["desk"]
    binding = desk["observer_binding"]
    if binding["generation"] != desk["session_generation"]:
        return
    try:
        activity({"jsonl_path": desk["jsonl_path"], "pane_pid": binding["pane_pid"],
                  "pane_started_at": binding["pane_started_at"]})
    except (OSError, ValueError, subprocess.SubprocessError):
        report("target_invalid", desk["stream_id"])
    else:
        report("healthy", desk["stream_id"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--config", type=Path)
    mode.add_argument("--observe-port", type=int)
    parser.add_argument("--seed-receipt", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if args.observe_port is not None:
        if args.seed_receipt or not 1 <= args.observe_port <= 65535:
            parser.error("observation requires a valid local port and no seed")
        try:
            observe(args.observe_port)
        except (OSError, ValueError, TimeoutError):
            LOG.info("heartbeat observation unavailable")
        return
    config = read_json(args.config)
    root = Path(config["state_dir"]).resolve()
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(root / "timer.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd):
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checker = Checker(config, root)
        timer = Timer(root, clock=time.time, capture=checker.capture, paste=checker.paste, activity=activity,
                      mail=checker.mail, ping=lambda *args: ping_loopback(config["url"], *args))
        if args.seed_receipt is None:
            timer.run()
        else:
            if timer.path.exists() or config.get("proof"):
                raise SystemExit("a seed may only initialize an unused production timer")
            receipt = read_json(args.seed_receipt)
            timer.refresh(receipt)
            binding = timer.state["binding"]
            if not binding:
                raise SystemExit("initial binding capture refused")
            timer.state.update(mode="on", seed_until=binding["expires_at"],
                               last_activity=activity(binding)[0])
            timer.save()
            LOG.info("heartbeat initial binding captured until %s", utc(binding["expires_at"]))


if __name__ == "__main__":
    main()
