"""Drive a dedicated synthetic web-gate daemon and an already paired simulator."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time


def advance(scratch, phase):
    command = scratch / "client-seam-command.json"
    done = scratch / "client-seam-command.done"
    if command.exists():
        raise RuntimeError("fixture busy")
    action = "promise-" + phase
    done.unlink(missing_ok=True)
    tmp = scratch / "promise-command.tmp"
    with tmp.open("x") as out:
        json.dump(dict(action=action), out)
    tmp.rename(command)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if done.exists() and done.read_text() == action:
            return json.loads((scratch / "promise-state.json").read_text())
        time.sleep(.1)
    raise RuntimeError("missing fixture receipt " + phase)


def expectations(state, phase, zone):
    required = ("events", "timeline", "show", "list", "overview", "home_history", "home_checkins", "thread_checkins")
    if state["denied"]["pentacle-mobile"] != dict(ping="connected", **dict.fromkeys(required, "scope_denied")):
        raise RuntimeError("missing restricted client control")
    proof = state["handoff"]
    if phase != "open" and (not proof or proof["delivered"] != 2 or proof["repeated"] != 0
                            or proof["previous"] == proof["current"] or not proof["brief_verified"]
                            or not proof["desk_replaced"]):
        raise RuntimeError("missing delivery or replacement")
    if (not state["pending"] or phase != state["phase"] or
            state["inventory"] != dict(count=1, ids=[state["thread"]], title=state["title"], preview="")):
        raise RuntimeError("wrong phase, inventory or pending state")
    options = dict(PHASE=phase, TITLE=r"\Q" + state["title"] + r"\E", PROTECTED=state["protected"],
                   INVENTORY="thread-inventory-" + state["thread"])
    for kind in ("home", "thread"):
        receipt = state["receipts"][kind]
        history = state["history"][kind]
        if (len(history) != {"open": 1, "due": 1, "delay": 2, "final": 3}[phase]
                or history[-1] != receipt or len({r["event_id"] for r in history}) != len(history)
                or len({r["publication_key"] for r in history}) != len(history)
                or any(r["owed_id"] != receipt["owed_id"] for r in history)):
            raise RuntimeError("unverified receipt sequence")
        name = kind.upper()
        if not receipt["publication_key"] or not receipt["event_id"] or bool(receipt["when"]) != (phase != "final"):
            raise RuntimeError("invalid fixture receipt")
        card = str(receipt["event_id"]) if kind == "home" else json.dumps(
            ["publication", receipt["publication_key"], "thread:" + state["thread"]], separators=(",", ":"))
        options[name + "_CARD"] = r"\Qmessage-card-" + card + r"\E"
        options[name + "_ROW"] = r"\Qtranscript-row-" + card + r"\E"
        options[name + "_MARKER"] = r"\Qcheck-in-" + card + r"\E"
        options[name + "_WORDS"] = receipt["message"]
        options[name + "_TIME"] = r"\Q" + subprocess.check_output([
            "node", "-e", """const {expectedTime} = require(process.argv[1]);
            process.stdout.write(expectedTime(JSON.parse(process.argv[2]), process.argv[3]) || 'settled');""",
            str(Path(__file__).with_name("thread_promises_scenario.js")), json.dumps(receipt), zone], text=True) + r"\E"
    return options


def fresh_epoch(reads, previous, phase):
    epochs = {}
    for row in reads:
        if row["client"] == "pentacle-mobile" and row["epoch"] > previous:
            if not row["valid"] or row["phase"] != phase:
                raise RuntimeError("invalid authenticated response")
            epochs.setdefault(row["epoch"], set()).add(row["kind"])
    complete = [epoch for epoch, kinds in epochs.items() if kinds == {"home", "thread", "list", "show", "timeline"}]
    if not complete:
        raise RuntimeError("missing fresh authenticated reads for both conversations")
    return max(complete)


def main():
    parser = argparse.ArgumentParser()
    for name in ("scratch", "mobile", "evidence", "simulator", "app-id", "build", "time-zone"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    scratch, mobile, evidence = map(lambda p: Path(p).resolve(), (args.scratch, args.mobile, args.evidence))
    if (scratch.stat().st_uid != os.getuid() or not scratch.name.startswith("pentacle-web-gate-")
            or json.loads((scratch / "client-seam-fixture.json").read_text())["stream_id"] != "local:web-gate-seam"
            or (scratch / "promise-state.json").exists()):
        raise RuntimeError("requires a fresh isolated daemon")
    flow = mobile / ".maestro/thread-promises.yaml"
    devices = json.loads(subprocess.check_output(["xcrun", "simctl", "list", "devices", "-j"]))["devices"]
    runtime, = [key for key, rows in devices.items() if any(
        d["udid"] == args.simulator and d["state"] == "Booted" for d in rows)]
    info = dict(build=args.build, app_id=args.app_id, flow_sha256=hashlib.sha256(flow.read_bytes()).hexdigest(),
                runtime=runtime, simulator=args.simulator, time_zone=args.time_zone)
    for name, root in (("mobile", mobile), ("producer", Path(__file__).resolve().parents[3])):
        info[name] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    info["dependencies"] = {str(name): hashlib.sha256((root / name).read_bytes()).hexdigest()
                            for root, name in ((mobile, "package-lock.json"),
                                               (Path(__file__).resolve().parents[3], "services/chat-stream-v2/requirements.txt"))}
    installed = subprocess.check_output(["xcrun", "simctl", "get_app_container", args.simulator,
                                         args.app_id, "app"], text=True).strip()
    build = subprocess.check_output(["plutil", "-extract", "CFBundleVersion", "raw",
                                     str(Path(installed) / "Info.plist")], text=True).strip()
    if build != args.build:
        raise RuntimeError("installed build differs from approved candidate")
    binary = subprocess.check_output(["plutil", "-extract", "CFBundleExecutable", "raw",
                                      str(Path(installed) / "Info.plist")], text=True).strip()
    info["executable_sha256"] = hashlib.sha256((Path(installed) / binary).read_bytes()).hexdigest()
    evidence.mkdir(mode=0o700, exist_ok=False)
    (evidence / "identity.json").write_text(json.dumps(info))
    reads = scratch / "promise-reads.jsonl"
    previous = 0
    for phase in ("open", "due", "delay", "final"):
        state = advance(scratch, phase)
        (evidence / (phase + ".json")).write_text(json.dumps(state))
        options = dict(expectations(state, phase, args.time_zone), APP_ID=args.app_id)
        before = reads.stat().st_size if reads.exists() else 0
        command = ["maestro", "--device", args.simulator, "test"]
        for key, value in options.items():
            command.extend(["-e", key + "=" + value])
        subprocess.run([*command, str(flow)], cwd=evidence, check=True)
        with reads.open() as log:
            log.seek(before)
            events = [json.loads(line) for line in log]
        previous = fresh_epoch(events, previous, phase)
        (evidence / (phase + "-verified.json")).write_text(json.dumps(
            dict(epoch=previous, reads=events, expected=options)))


if __name__ == "__main__":
    main()
