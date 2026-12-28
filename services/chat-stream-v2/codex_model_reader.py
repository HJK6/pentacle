"""Read from a Codex transcript what the agent runs on and which turns were refused.

The service uses it for its own agents and the satellite for the agents of its host. It keeps no
state: the caller gives a byte offset and gets the offset behind the last complete record."""

from __future__ import annotations

import json
import os
from typing import Any, NamedTuple

from codex_rollout_norm import (POLICY_REFUSALS, codex_is_guardian_review, codex_model_settings, codex_session_identity,
                                normalize_codex_rollout_record)

#: Only lines with one of these can matter, so a long transcript is not decoded.
MARKS = (b'"turn_context"', b'"thread_settings_applied"', b'"model_reroute"', b'"codex_error_info"')


class Reading(NamedTuple):
    source: dict[str, Any]
    start: int
    #: Behind the last newline that was there.
    position: int
    #: The raw end, taken before the first record was read.
    end: int
    items: list[dict[str, Any]]
    #: The reader itself has seen the file shorter than before.
    cut: bool = False


def read_transcript(path: str, start: int, *, session_id: str = "") -> Reading | None:
    """None when this is not a readable transcript of that native session."""
    try:
        with open(path, "rb") as handle:
            info = os.fstat(handle.fileno())
            native = _identity(handle.readline())
            if not native or (session_id and native != session_id):
                return None
            source = {"file": [info.st_dev, info.st_ino], "session": native}
            items: list[dict[str, Any]] = []
            position = start
            if info.st_size >= start:
                handle.seek(start)
                for line in handle:
                    if not line.endswith(b"\n"):
                        break
                    position += len(line)
                    if any(mark in line for mark in MARKS):
                        items += _items(line, native, position)
                    if position >= info.st_size:
                        break  # What comes later belongs to the next reading.
            return Reading(source, start, position, info.st_size, items)
    except OSError:
        return None


def _identity(line: bytes) -> str:
    try:
        record = json.loads(line)
    except ValueError:
        return ""
    return "" if codex_is_guardian_review(record) else codex_session_identity(record)


def _items(line: bytes, native: str, position: int) -> list[dict[str, Any]]:
    try:
        record = json.loads(line)
    except ValueError:
        return []
    if not isinstance(record, dict):
        return []
    place = {"position": position, "at": record.get("timestamp")}
    settings = codex_model_settings(record, native)
    if settings is not None:
        return [{**place, "turn": record["type"] == "turn_context", **settings}]
    return [{**place, "turn": False, "refused": event["raw"]["provider_error_code"]}
            for event in normalize_codex_rollout_record(record, host="", session_name="", session_id=native)
            if event["raw"].get("provider_error_code") in POLICY_REFUSALS]


class RemoteReader:
    """The satellite's side: one reading per Codex agent in each push, and answers to fresh requests."""

    def __init__(self) -> None:
        self.places: dict[str, tuple[dict[str, Any], int]] = {}
        #: The process and file last read, and its raw end. A shorter file is told until the service has
        #: acknowledged it. Nothing of that counts for another process or file.
        self.ends: dict[str, tuple[tuple[str, dict[str, Any]], int]] = {}
        self.cuts: set[str] = set()
        self.asked: dict[str, list[str]] = {}
        self._told: set[str] = set()

    def collect(self, tails: list[tuple[str, str, str, str]]) -> list[dict[str, Any]]:
        """`tails` holds (stream, path, native session, pane pid) of every Codex agent found in this pass.

        An agent whose transcript cannot be read gets no answer, so the service accepts no report from it."""
        found, items = set(), []
        self._told = set()
        for stream_id, path, native, pane_pid in tails:
            if not path or not native or not pane_pid:
                continue
            source, place = self.places.get(stream_id, ({}, 0))
            reading = read_transcript(path, place if source.get("session") == native else 0, session_id=native)
            if reading is None:
                continue
            if source and reading.source != source:
                reading = read_transcript(path, 0, session_id=native) or reading
            found.add(stream_id)
            run = (pane_pid, reading.source)
            known, end = self.ends.get(stream_id, (run, 0))
            if known != run:
                self.cuts.discard(stream_id)
            elif reading.end < end:
                self.cuts.add(stream_id)
            self.ends[stream_id] = (run, reading.end)
            answers, shorter = self.asked.get(stream_id) or [], stream_id in self.cuts
            if answers or not source or reading.position > reading.start or shorter or reading.source != source:
                items.append({"stream_id": stream_id, "source_pane_pid": pane_pid, "answers": answers,
                              **reading._replace(cut=shorter)._asdict()})
                self._told.add(stream_id)
        self.places = {stream_id: place for stream_id, place in self.places.items() if stream_id in found}
        self.ends = {stream_id: end for stream_id, end in self.ends.items() if stream_id in found}
        self.cuts &= found
        return items

    def acknowledge(self, block: Any) -> None:
        """The service names what it has stored, and what it wants to know next."""
        if not isinstance(block, dict):
            self.places, self.asked = {}, {}
            return
        for stream_id, place in block["places"].items():
            self.places[stream_id] = (place["source"], place["position"])
            if stream_id in self._told:
                self.cuts.discard(stream_id)
        self.asked = block["asked"]
