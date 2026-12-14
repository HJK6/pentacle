"""Load one approved release-pin and its immutable evidence."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
from types import MappingProxyType


ACTIVATION = frozenset(("subscriptions", "row1", "tracking", "queued_send", "ack_text", "deferral", "owed", "hosts"))
ITEMS = frozenset(("slice1_fix", "slice2", "folder_trust", "slice4"))
GATE_TIERS = frozenset(("daemon_contract", "contract", "unit", "smoke"))
EVIDENCE = frozenset(("stage", "prior", "helper", "gate", "terminal", "lease", "schema_timing", "schema_section"))
OPTIONAL_EVIDENCE = frozenset(("approval", "schema_prebuild"))
JSON_LIMIT = 8 * 1024 * 1024


class Refusal(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Refusal(message)


def fields(value, expected, name):
    require(isinstance(value, dict) and set(value) == set(expected), f"invalid fields for {name}")
    return value


def hex_id(value, size=40):
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{size}}}", value) is not None


def timestamp(text):
    try:
        value = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        raise Refusal("invalid release time") from None
    require(value.utcoffset() == timedelta(0), "release times must use UTC")
    return value


def digest(data):
    return sha256(data).hexdigest()


def canonical_digest(data):
    return digest(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())


def object_list(value, name):
    require(isinstance(value, list) and all(isinstance(entry, dict) for entry in value),
            f"invalid list for {name}")
    return value


def unique_json(data):
    def object_from(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f"duplicate packet field {key}")
            result[key] = value
        return result

    def bad_number(_):
        raise Refusal("non-finite packet number")

    try:
        return json.loads(data, object_pairs_hook=object_from, parse_constant=bad_number)
    except (UnicodeError, json.JSONDecodeError):
        raise Refusal("packet evidence is not valid JSON") from None


def read_under(root, name):
    require(isinstance(name, str) and bool(name) and "\\" not in name, "invalid packet evidence path")
    path = PurePosixPath(name)
    require(not path.is_absolute() and ".." not in path.parts and str(path) == name and path.parts,
            "packet evidence path must stay inside the packet")
    try:
        with ExitStack() as opened:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            opened.callback(os.close, directory)
            for part in path.parts[:-1]:
                directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                opened.callback(os.close, directory)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                        "packet evidence must be a singly linked regular file")
                data = file.read(JSON_LIMIT + 1)
                require(len(data) <= JSON_LIMIT, "packet evidence exceeds the JSON size limit")
                return data
    except (OSError, ValueError) as exc:
        if isinstance(exc, Refusal):
            raise
        raise Refusal("cannot open bound packet evidence") from None


def freeze(data):
    if isinstance(data, dict):
        return MappingProxyType({key: freeze(value) for key, value in data.items()})
    if isinstance(data, list):
        return tuple(freeze(value) for value in data)
    return data


@dataclass(frozen=True)
class Window:
    name: str
    start: datetime
    cutoff: datetime
    rollback_until: datetime


def window(name, data):
    fields(data, ("start", "cutoff", "rollback_until"), name)
    start, cutoff, end = (timestamp(data[key]) for key in ("start", "cutoff", "rollback_until"))
    require(start < cutoff <= end, f"invalid {name} window bounds")
    return Window(name, start, cutoff, end)


@dataclass(frozen=True)
class ReleasePin:
    sha256: str
    plan: MappingProxyType
    evidence: MappingProxyType
    schema_timing_bytes: bytes
    windows: tuple[Window, ...]

    def evidence_copy(self, kind):
        """Return an isolated JSON value for a verifier that expects dicts and lists."""
        def copy(value):
            if isinstance(value, MappingProxyType):
                return {key: copy(part) for key, part in value.items()}
            if isinstance(value, tuple):
                return [copy(part) for part in value]
            return value

        return copy(self.evidence[kind])

    def apply_window(self, now):
        for item in self.windows:
            if item.start <= now < item.cutoff:
                return item
        raise Refusal("outside an authorized apply window")


def validate_gate(pin, proof):
    gating, target = pin["gating"], pin["candidate"]
    gate, terminal, lease = (proof[key] for key in ("gate", "terminal", "lease"))
    source = gate.get("source")
    tested = gating["tested"]
    require(isinstance(source, dict) and gate.get("gate") == "merge"
            and gate.get("finished") is True and gate.get("passed") is True
            and gate.get("sha") == source.get("sha_before") == source.get("sha_after") == tested
            and source.get("clean_before") is True and source.get("clean_after") is True,
            "merge gate did not pass on the clean tested commit")
    raw_tiers = object_list(gate.get("tiers"), "gate tiers")
    require(all(isinstance(tier.get("tier"), str) for tier in raw_tiers), "invalid gate tier name")
    tiers = {tier["tier"]: tier for tier in raw_tiers}
    require(len(tiers) == len(raw_tiers) and GATE_TIERS <= set(tiers)
            and all(tiers[key].get("passed") is True for key in GATE_TIERS)
            and tiers["daemon_contract"].get("contract_base") == gating["base"],
            "merge gate tiers or comparison base differ")
    gate_sha = pin["artifacts"]["gate"]["sha256"]
    require(gate.get("schema") == "pentacle.v2.gate-evidence.v1"
            and terminal.get("schema") == "pentacle.test-attempt-event.v1"
            and isinstance(terminal.get("attempt_id"), str)
            and terminal.get("state") == "terminal" and terminal.get("outcome") == "pass"
            and any(entry.get("sha256") == gate_sha for entry in object_list(terminal.get("evidence"), "terminal evidence")),
            "passing terminal receipt does not bind the merge gate")
    require(lease.get("id") == gating["lease_id"] and lease.get("commit") == tested
            and isinstance(lease.get("hold_id"), str) and lease["hold_id"].startswith("hold-")
            and "window" in gate and gate["window"] in (None, lease["hold_id"])
            and timestamp(lease.get("started_at")) <= timestamp(gate.get("generated_at"))
            <= timestamp(terminal.get("at")) <= timestamp(lease.get("expires_at")),
            "gate lease does not match tested commit and window")
    if gating["mode"] == "exact_landed":
        require(tested == target["commit"] and "approval" not in proof,
                "exact-landed admission requires a gate for the landed commit")
    else:
        approval = fields(proof.get("approval"), ("ruling", "candidate", "tested", "tree", "proofs"), "same-tree approval")
        require(tested != target["commit"] and isinstance(approval["ruling"], str) and approval["ruling"].strip()
                and (approval["candidate"], approval["tested"], approval["tree"])
                == (target["commit"], tested, target["tree"])
                and approval["proofs"] == {key: pin["artifacts"][key]["sha256"]
                                             for key in ("gate", "terminal", "lease")},
                "same-tree approval does not cover this release and exact proof set")


def load_release_pin(path, expected_sha256):
    path = Path(path)
    require(path.name == "release-pin.json" and hex_id(expected_sha256, 64),
            "an approved release-pin SHA256 is required")
    raw = read_under(path.parent, path.name)
    require(digest(raw) == expected_sha256, "release-pin differs from the approved digest")
    pin = fields(unique_json(raw), ("schema", "prior", "candidate", "gating", "windows", "sealed_at",
                                    "hosts", "activation", "items", "schema_steps", "schema_timing_sha256",
                                    "artifacts"), "release pin")
    prior = fields(pin["prior"], ("commit", "tree", "pid", "mode", "activated_at"), "prior runtime")
    target = fields(pin["candidate"], ("commit", "tree", "parents"), "landed candidate")
    gating = fields(pin["gating"], ("mode", "tested", "base", "lease_id"), "gate identity")
    require(pin["schema"] == "pentacle.release-pin.v1" and gating["mode"] in ("exact_landed", "same_tree"),
            "unsupported release pin or gate mode")
    require(all(hex_id(value) for value in (prior["commit"], prior["tree"], target["commit"],
                                           target["tree"], gating["tested"], gating["base"]))
            and prior["commit"] != target["commit"] and type(prior["pid"]) is int and prior["pid"] > 0,
            "invalid prior, landed or gate identity")
    mode = fields(prior["mode"], ("configured", "effective", "master"), "prior Row 1 mode")
    require(mode["configured"] in ("on", "off", "observe") and type(mode["master"]) is bool
            and mode["effective"] == (mode["configured"] if mode["master"] else "off"),
            "invalid effective prior Row 1 mode")
    require(isinstance(target["parents"], list) and target["parents"] and all(map(hex_id, target["parents"]))
            and isinstance(gating["lease_id"], str) and gating["lease_id"].startswith("gate-"),
            "invalid candidate ancestry or lease")
    hosts = pin["hosts"]
    require(isinstance(hosts, list) and hosts
            and all(isinstance(host, str) and re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,63}", host) for host in hosts)
            and len(set(hosts)) == len(hosts), "invalid authorized hosts")
    fields(pin["activation"], ACTIVATION, "activation dispositions")
    require(all(type(value) is bool for value in pin["activation"].values()), "activation dispositions must be boolean")
    require(not pin["activation"]["row1"] or mode["master"], "Row 1 activation requires an enabled digest master")
    items = pin["items"]
    require(isinstance(items, dict) and set(items) <= ITEMS, "unknown release item")
    for item in items.values():
        fields(item, ("commit", "evidence"), "release item")
        require(hex_id(item["commit"]) and hex_id(item["evidence"], 64), "invalid release item identities")
    steps = pin["schema_steps"]
    require(isinstance(steps, list) and all(isinstance(step, str) and step for step in steps)
            and len(set(steps)) == len(steps), "invalid schema timing step list")

    clock = fields(pin["windows"], ("stage_open", "primary", "fallback"), "windows")
    stage_open = timestamp(clock["stage_open"])
    sealed_at = timestamp(pin["sealed_at"])
    windows = (window("primary", clock["primary"]),)
    if clock["fallback"] is not None:
        windows += (window("fallback", clock["fallback"]),)
        require(windows[0].rollback_until <= windows[1].start, "release windows overlap")
    require(stage_open <= sealed_at < windows[0].start, "packet seal is outside its staging period")

    artifacts = pin["artifacts"]
    require(isinstance(artifacts, dict) and EVIDENCE <= set(artifacts)
            and set(artifacts) <= EVIDENCE | OPTIONAL_EVIDENCE | set(items), "missing or unsupported packet evidence")
    data = {}
    schema_timing_bytes = b""
    for key, binding in artifacts.items():
        fields(binding, ("path", "sha256"), "artifact binding")
        payload = read_under(path.parent, binding["path"])
        require(hex_id(binding["sha256"], 64) and digest(payload) == binding["sha256"], f"packet artifact differs: {key}")
        if key in items:
            require(items[key]["evidence"] == binding["sha256"], "item evidence digest differs")
        if key == "schema_timing":
            schema_timing_bytes = payload
        data[key] = unique_json(payload)
        require(isinstance(data[key], dict), f"packet artifact must be an object: {key}")
    require(set(items) <= set(data), "missing release item evidence")
    require("slice4" not in items or data["slice4"].get("request_mode") == "off",
            "Slice 4 candidate request mode must be off")
    stage = data["stage"]
    require((stage.get("commit"), stage.get("tree")) == (target["commit"], target["tree"])
            and stage_open <= timestamp(stage.get("completed_at")) <= sealed_at and stage.get("hosts") == hosts,
            "staging did not prove the candidate and authorized hosts before seal")
    require(data["prior"] == prior, "prior runtime differs from its receipt")
    schema = data["schema_timing"]
    scope = schema.get("scope")
    timings = object_list(schema.get("steps"), "schema timings")
    require(pin["schema_timing_sha256"] == canonical_digest(schema)
            and schema.get("schema") == "pentacle.schema-timing.v1"
            and isinstance(scope, dict) and scope.get("prior") == prior["commit"]
            and scope.get("candidate") == target["commit"]
            and hex_id(scope.get("capture_sha256"), 64)
            and timestamp(prior.get("activated_at")) <= timestamp(scope.get("captured_at"))
            <= timestamp(schema.get("completed_at")) <= sealed_at
            and [row.get("name") for row in timings] == steps
            and all(row.get("passed") is True for row in timings),
            "schema timing does not bind this candidate, prior and inventory")
    section = data["schema_section"]
    require(section.get("schema") == "pentacle.release-schema-timing.v1"
            and section.get("scope") == scope and section.get("timing") == schema
            and section.get("inventory_ids") == steps
            and section.get("timing_raw_sha256") == artifacts["schema_timing"]["sha256"]
            and section.get("timing_canonical_sha256") == pin["schema_timing_sha256"],
            "schema section and bound timing receipt differ")
    validate_gate(pin, data)
    return ReleasePin(expected_sha256, freeze(pin), freeze(data), schema_timing_bytes, windows)
