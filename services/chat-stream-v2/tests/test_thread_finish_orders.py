"""Every order of what can happen to a thread while somebody finishes it, compared with an independent model.

The world is the fixture of the thread task, copied into memory. A savepoint per action lets all longer orders share
the work of their beginning. The model never reads the service: `Model` says what has to hold and `errors` compares.
The suite runs all orders of up to three actions. `tools/finish_orders.py` runs four and long random ones."""

from collections import Counter
from contextlib import contextmanager, nullcontext
from copy import copy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import re
import sqlite3
import sys
from time import monotonic, time
from types import SimpleNamespace

import pytest

from _shared.notifications_store import NotificationStore
from store_work_index import effective_membership_ids_conn
from test_thread_direct import install_transcript
from test_thread_record import APPEND, OPERATOR, opened, rpc
from test_thread_replace import another
from test_thread_rolling import tap
from test_thread_task import SEAT_A, SEAT_B, SENDER, case
import thread_archive as archive
import thread_chat as chats
import thread_duties as duties
import thread_filing as filing
import thread_finish_notice as notice
import thread_lead_publish as publish
import thread_leads as leads
import thread_lifecycle as lifecycle
import thread_record as record
import thread_registry as registry
import thread_replace as swaps
import thread_review as review
import thread_review_events as events
import thread_rolling as rolling
import thread_staffing as staffing
import thread_tags as tags

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")

#: What each letter does. A capital finish meets an unfinished report and has to wait, a small one meets nothing.
#: A digit sends the frame of that number again. Two signs in front of a letter let it come in between:
#: `!` while a check cannot read its source, `+` while a check that would finish has read it and not yet written.
#: In long orders also `~` while a Delete has read and not yet written, and `^` while the agent closes with the last close message.
ACTIONS = dict(
    W="Delete on the web", P="Delete on the phone", U="Delete from a screen of the very beginning, delivered now",
    V="the preview is approved", D="the desk finishes", Q="the desk finishes while it files",
    A="the operator says close, and the agent does", O="the agent closes with the last close message",
    c="the operator says close, and the agent has not done it yet", z="the same in the main chat", H="keep open",
    T="keep open for a time", K="keep open on the preview",
    L="the hold is lifted", t="the hold runs out", E="the desk files and decides nothing", X="not now", f="written feedback",
    N="a message in the thread", b="a message in the main chat, filed in the thread", n="a message in the agent's chat",
    j="the same, not filed before the next action is over",
    S="the operator swaps the agent", s="the desk swaps the agent", h="a message to the new agent, which does not lead yet", k="the swap fails", l="the new agent leads",
    J="another agent is assigned", G="the agent is lost", Y="the desk calls the agent ready", M="merged into another thread",
    R="reopened", Z="the service restarts", B="a check that still has to wait", C="a check that need not wait",
    F="a check whose source fails", I="a finished thread is merged into this one", i="an open thread is merged into this one",
    g="the last merge is undone", e="a placement of the desk from the very beginning, delivered now",
    r="the approval of a preview from before the update, delivered now")
LATE = "~N ~n ~H ~X ~M ^N ^n ^H ^X ^M".split()
ACTIONS["."] = "more than a second passes"  # Only in long orders. In the others everything happens within one second.
FINISHES = "WwPpDdQqAaVvOoUer"
BETWEEN = "DWHNM"
#: The error of a finish that would only push out a Delete of the operator.
BLOCKED = "thread_operator_finish_waiting"
CONFLICT, MERGED, KEPT, SOURCE = ("thread_revision_conflict", "thread_merged", "thread_kept_open", "thread_ledger_source_unavailable")
STARTS = {"thread": "the close message stands in the thread", "chat": "it stands in the agent's own chat",
          "main": "it stands in the main chat and is filed in the thread",
          "legacy": "the thread was held and released by a version without a mark for it",
          "plain": "it comes from that version too, with a preview and without a hold"}
#: The agents that swaps start, one after the other. A swap takes two actions and a long order has ten.
STARTED = tuple(f"{SEAT_A.partition(':')[0]}:started-{number}" for number in range(1, 6))
TOKEN = re.compile(r"[mxuy!+]?[0-9]|[!+~^]?[A-Za-z]|\.")


class Branch(sqlite3.Connection):
    """The transactions of the service become savepoints. `submit` owns the matching release or rollback."""

    def execute(self, sql, *args):
        return super().execute("SAVEPOINT service_begin" if sql.strip().upper() == "BEGIN IMMEDIATE" else sql, *args)

    def commit(self):
        pass

    def rollback(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    @contextmanager
    def point(self, name, *, revert=False):
        self.execute("SAVEPOINT " + name)
        try:
            yield
        except BaseException:
            self.execute("ROLLBACK TO " + name)
            raise
        else:
            if revert:
                self.execute("ROLLBACK TO " + name)
        finally:
            self.execute("RELEASE " + name)


async def discard(*args, **kwargs):
    return "synthetic"


def client(name):
    actor = "operator:" + name
    return dict(operator_authenticated=True, operator_principal=actor, transport="v2", credential_id=name,
                current_operator=lambda: actor, operator_trusted=True,
                connection_client={"W": "pentacle", "P": "pentacle-mobile"}[name])


class World:
    def __init__(self, fixture, conn, other, neighbour, done, letters, questions, monkeypatch):
        h = fixture.h
        self.done, self.clock = done, float(int(time()) + 2)  # After all that is in the file, at the beginning of a second.
        self.conn, self.t, self.other, self.neighbour, self.auth = conn, h.thread, other, neighbour, fixture.auth
        self.l = copy(h.ledger)
        self.l.server = copy(self.l.server)
        self.l.server.operator_credential_registry = SimpleNamespace(load=lambda: SimpleNamespace(
            credentials={name: dict(client_kind=client(name)["connection_client"]) for name in "WP"}))
        self.l.server.sessions = None
        self.l._composite = h.composite
        self.l._store = copy(h.store)
        self.l.filing = None  # `file` is the filing pass.
        self.l.questions_path = questions
        self.l.write = self.l._store.submit = self.l._store.read_feature = self.submit
        self.l._store.on_home_started = None
        self.stream, self.desk, self.letters = self.l.composite_stream, (SEAT_A, h.gen[SEAT_A]), letters
        self.titles = [registry._show(conn, self.stream, thread)["title"] for thread in (h.thread, other, neighbour)]
        self.between = self.before_write = None
        self.fails, self.unfiled, self.facts, self.now = False, (), dict(busy=True, reports=[]), self.clock
        monkeypatch.setattr(duties, "review_facts", self.review_facts)
        monkeypatch.setattr(archive, "settle", discard)  # No pane ends.
        monkeypatch.setattr(publish, "fanout", discard)
        monkeypatch.setattr(notice, "announce", lambda *_: None)
        monkeypatch.setattr(swaps, "start", lambda *_: None)
        monkeypatch.setattr(staffing, "time", lambda: self.now)
        world = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                world.clock += 0.000002
                return datetime.fromtimestamp(world.clock, tz)

        for name, module in list(sys.modules.items()):
            if name.startswith("thread_") and getattr(module, "datetime", None) is datetime:
                monkeypatch.setattr(module, "datetime", Clock)

    async def submit(self, step, **kwargs):
        if self.before_write:  # What was read is known, nothing of it is written yet.
            hook, self.before_write = self.before_write, None
            await hook()
        with self.conn.point("service"):
            return step(self.conn)

    async def review_facts(self, stack, assets, sources, assignments):
        if self.neighbour in sources:
            return dict(busy=True, reports=[])
        facts, self.before_write, self.between = self.facts, self.between, None
        if self.fails:
            self.fails = False
            raise ValueError(SOURCE)
        return facts

    def sql(self, statement, *args):
        return self.conn.execute(statement, args)

    def revision(self):
        return registry.revision(self.conn, self.t)

    def lead(self):
        return leads.current_lead(self.conn, self.t)

    def frame(self, kind, key, source=None, named=()):
        args = dict(thread_id=self.t, request_id=key)
        if kind in "WP":
            args.update(expected_revision=self.revision(), expected_lead=self.lead())
        elif kind == "A":
            args.update(operator_source=source, reason="Done", final="Filed " + source, members=[list(named)])
        elif kind == "Q":  # A placement carries its exact revision. The reason tells two decisions apart.
            args = dict(self.placement(), review=dict(kind="finish", reason="Filed " + key))
        elif kind == "D":
            args.update(reason="Done")
        return kind, args

    async def call(self, frame, clear=False, who=None):
        kind, args = frame
        self.facts = dict(busy=not clear, reports=[])
        if kind in "WP":
            return await archive.request(self.l, args, client(kind))
        if kind in "QHTL":
            with self.conn.point("placement"):
                return rolling.place(self.conn, self.l, args, self.desk, self.facts, [])
        if kind in "VKXf":
            with self.conn.point("answer"):
                return rolling._answer(self.conn, self.l, args, "operator:W", self.facts, [], [])
        if kind == "N":
            return await record.admit(self.l, args, OPERATOR)
        if kind in "Ss":
            return await swaps.request(self.l, swaps.REPLACE, args, client("W") if kind == "S" else self.auth(SEAT_A))
        return await self.l._finish(args, self.auth(who or (SEAT_A if kind == "D" else self.lead()["stream_id"])))

    def placement(self, **extra):
        return dict(thread_id=self.t, expected_revision=self.revision(), places=[],
                    filing_position=review._position(self.conn, self.t), **extra)

    def place(self, **extra):
        with self.conn.point("place"):
            return rolling.place(self.conn, self.l, self.placement(**extra), self.desk, self.facts, [])

    def preview(self, kind, key):
        self.place(review=dict(kind="close", reason="Done", show_first_message_id="preview"))
        card = rolling._current(self.conn, self.l, self.t, events.job(self.conn, self.t))
        assert card
        answer = tap(card, dict(V="approve", K="keep_open").get(kind, "not_now"), key=key)
        return kind, dict(answer, thread_id=self.t, **(dict(text="Wait, I have another question.") if kind == "f" else {}))

    def say(self, key, words):
        return "N", dict(thread_id=self.t, request_id=key, input=words)

    def send(self, key, stream=None):
        """A message in the chat of the agent, as `Comms` left it in `letters` when it was really sent."""
        lead = leads.current_assignment(self.conn, self.t)
        stream = stream or lead["stream_id"]
        saved, event = self.letters[stream]
        last = self.sql("SELECT max(event_id) FROM session_event_tail").fetchone()[0]

        # The receipt has whole seconds, as `iso_now` writes them. The transcript of the agent has thousandths.
        words, sent = "Question " + key, datetime.fromtimestamp(self.clock, timezone.utc)
        now, received = (sent.isoformat(timespec=size).replace("+00:00", "Z") for size in ("milliseconds", "seconds"))
        digest = hashlib.sha256(words.encode()).hexdigest()

        def own(row, **changed):
            text = json.dumps(row)
            for name, value in {"receipt-of-letter": "receipt-" + key, "time-of-letter": now, "digest-of-letter": digest,
                                "Question letter": words, "letter": key}.items():
                text = text.replace(name, value)
            return dict(json.loads(text), **changed)

        body = json.loads(own(event)["event_json"])
        body["raw"]["native_block_spans"] = [[0, 0, len(words)]]
        body = json.dumps(body, sort_keys=True)
        self.insert("session_event_tail", own(event, event_id=last + 1, event_json=body, recorded_at=time(),
                                              event_key=hashlib.sha256(body.encode()).hexdigest()))
        for row in saved:
            meta = json.loads(own(row)["meta_json"])
            if "_registered_chat" in meta:
                meta["_registered_chat"]["assignment_sequence"] = lead["assignment_sequence"]
            if "_input_proof" in meta:
                meta["_input_proof"].update(proof_watermark=last, wire_length=len(words))
            self.insert("v2_send_receipts", own(row, meta_json=json.dumps(meta), created_at=received))
        self.unfiled += ((stream, key),)

    def tell_desk(self, key, words):
        """A message in the main chat, which the desk files in the thread. The apps give it two IDs: the receipt stands
        under the one of the request, everything else under the one of the message."""
        text = json.dumps(self.letters["main"])
        now = datetime.fromtimestamp(self.clock, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        for name, value in {"time-of-letter": now, "Main letter": words, "letter": key}.items():
            text = text.replace(name, value)
        route, receipt, event = json.loads(text)
        # Allocate in this branch. The template's event ID comes from a different database.
        event.pop("event_id")
        event["event_key"] = hashlib.sha256(event["event_json"].encode()).hexdigest()
        route["event_id"] = self.insert("session_event_tail", event)
        self.insert(tags.ROUTE_TABLE, route)
        self.insert(tags.RECEIPT_TABLE, receipt)
        tags.file_classification(self.conn, self.stream, {key: dict(tags=["thread:" + self.t])}, *self.desk, ledger=self.l)

    def insert(self, table, row):
        return self.sql(f"INSERT INTO {table}({','.join(row)}) VALUES ({','.join('?' * len(row))})", *row.values()).lastrowid

    def file(self):
        for stream, key in self.unfiled:
            for row in tags.receipt_rows(self.conn, key, stream).fetchall():
                if tags.direct_receipt(row) or tags.proven_receipt(row):
                    filing._file_receipt(self.conn, row, datetime.fromtimestamp(0, timezone.utc), SEAT_A,
                                         effective_membership_ids_conn(self.conn), self.l)
        self.unfiled = ()

    def change(self, kind, key, source=None, survivor=None, *, guard=None):
        source = source or self.t
        args = dict(thread_id=source, request_id=key, expected_revision=registry.revision(self.conn, source), reason="Test")
        if survivor:
            args.update(survivor_id=survivor, expected_survivor_revision=registry.revision(self.conn, survivor))
        elif kind == "lead.set":
            args = dict(thread_id=self.t, stream=SENDER if self.lead() and self.lead()["stream_id"] == SEAT_B else SEAT_B)
        with self.conn.point("registry"):
            if kind == "reopen":
                from test_thread_filing import set_stored_answer
                args["ruling_id"] = "resume-" + args["expected_revision"]
                proposal = lifecycle.proposal(self.conn, self.stream, "thread.reopen", args)
                self.questions.create_agent_question(envelope=dict(proposal, producer_stream_id=self.desk[0],
                                                                   producer_session_generation=self.desk[1]))
                set_stored_answer(self.questions, args["ruling_id"],
                                  dict(actor_class="direct_operator", actor_verified=True, selections=["approve"]))
                result = registry.request(self.conn, self.stream, "thread.reopen", args, *self.desk,
                                          questions_path=self.l.questions_path, guard=guard)
            else:
                result = registry.request(self.conn, self.stream, "thread." + kind, args, "operator:fixture", None,
                                          guard=guard)
            if kind == "lead.set":
                chats.register_lead(self.conn, dict(result, stream_id=self.stream))
        return result

    def successor(self):
        """The agent of the running swap. Each one has a new name. Only the desk can assign an agent that has led before."""
        return STARTED[self.sql("SELECT count(*) FROM v2_thread_replacements WHERE thread_id=?", self.t).fetchone()[0] - 1]

    def alive(self, stream, alive=True):
        self.sql("UPDATE sessions SET pane_status=? WHERE host=? AND session_name=?",
                 "pane_alive" if alive else "pane_dead", *stream.split(":", 1))

    def move(self, state):
        """The next step of a swap whose new agent runs. From the first one on the swap names it."""
        row, new = swaps.pending(self.conn, self.t), self.successor()
        generation = self.auth(new)["session_generation"]
        assert swaps._move(self.conn, row, state, successor_stream=new, successor_generation=generation)
        return row, new, generation

    async def land(self, *, operator):
        """The end of a swap that went well, after the new agent has confirmed."""
        with self.conn.point("land"):
            row, new, generation = self.move("moving")
            leads.follow_seat(self.conn, row["source_stream"], row["source_generation"], new, generation)
            self.alive(new)
            self.alive(row["source_stream"], False)
            current = swaps.pending(self.conn, self.t)
            key = "switch-" + row["operation_id"] if operator else None
            assert current["prompt_request_id"] == key
            assert await swaps._resolve(self.l, current) is True
            assert not swaps.pending(self.conn, self.t)
            if key:
                assert record.lookup(self.conn, key)["body"] == row["prompt"]
        return new, key

    def fail(self):
        with self.conn.point("fail"):
            swaps._fail(self.conn, swaps.pending(self.conn, self.t), "spawn_failed")

    async def check(self, *, busy=False, fails=False, between=None):
        self.facts, self.fails, self.between = dict(busy=busy, reports=[]), fails, between
        self.now += 4000
        await staffing.retry(self.l)
        assert not self.fails and self.between is self.before_write is None

    def restart(self):
        """The database stays. The ledger is made again, and its tables pass the start of the service."""
        registry.initialize(self.conn)
        staffing.initialize(self.conn)
        fresh = type(self.l)(self.l.store, self.l.composite, self.l.server)
        fresh.questions_path, fresh.write = self.l.questions_path, self.submit
        self.l = fresh

    def rows(self, thread):
        """All that a finish can write for this thread."""
        job = dict(events.job(self.conn, thread) or {})
        intent = json.loads(job.pop("finish_intent", None) or "{}")
        job.pop("task_due_at", None)
        found = {"job": job, "intent": {name: value for name, value in intent.items() if name not in ("wait_code", "retry_at")}}
        for name, query, value in (
                ("decisions", "SELECT * FROM v2_thread_finish_decisions WHERE thread_id=? ORDER BY request_id", thread),
                ("history", "SELECT * FROM v2_thread_events WHERE thread_id=? ORDER BY sequence", thread),
                ("review", "SELECT * FROM v2_thread_reviews WHERE thread_id=?", thread),
                ("duties", "SELECT * FROM v2_assistant_owed WHERE source_id LIKE ? ORDER BY owed_id", thread + ":%"),
                ("words", f"SELECT publication_key FROM {tags.PUBLICATION_TABLE} WHERE publication_key LIKE ? ORDER BY rowid",
                 f"thread-final:{thread}:%"),
                ("members", """SELECT m.* FROM v2_thread_native_members m JOIN v2_thread_native_finals f USING(event_id)
                    WHERE f.thread_id=? ORDER BY m.stream,m.request_id""", thread),
                ("answered", f"SELECT input_identity,answered_by_event_id FROM {tags.ROUTE_TABLE} WHERE stream_id=? ORDER BY rowid",
                 "thread:" + thread)):
            found[name] = [tuple(row) for row in self.sql(query, value)]
        return found


@dataclass(frozen=True)
class Request:
    frame: tuple
    writer: str | None = None
    key: str = ""
    version: int = 0

    @property
    def kind(self):
        return self.frame[0]

    @property
    def operator(self):
        return self.kind in "WPV"


@dataclass
class Model:
    state: str = "open"
    held: str = ""
    preview: bool = False
    feedback: bool = False
    inputs: tuple = ("preview", "old")
    owed: frozenset = frozenset()
    credited: frozenset = frozenset()
    #: The one message that may still close the thread: the operator's latest word, as long as nothing contradicts it.
    consent: str | None = "old"
    #: The close message that `O` uses.
    word: str = "old"
    #: Whether it was said during a swap. No agent hears of it before the swap has ended.
    unheard: bool = False
    unused: bool = True
    #: The messages from the main chat. They are answered there, so no finish of a thread settles one of them.
    main: frozenset = frozenset()
    #: Counts what changes the thread. A finish belongs to one number.
    version: int = 0
    #: Frames that were made at the very beginning. They belong to version 0.
    buffered: str = "Ue"
    lead: str | None = SEAT_B
    gone: bool = False
    loss: bool = False
    log: tuple = ()
    current: Request | None = None
    #: Whether the operator has said something else since the current finish was given.
    heard: bool = False
    admitted: frozenset = frozenset()
    done: tuple = ()
    words: tuple = ()
    #: Every finish that waited and ended without success, with the reasons that may be given for it.
    over: tuple = ()
    #: The last one of the operator that ended without a later word of theirs.
    lost: tuple = ()
    swap: str = ""
    said: tuple = ()
    #: The old close message in the chat of the first agent. When that agent left by a swap and the agent changes once
    #: more, nothing proves any longer who answered it. Then it stays with the desk.
    proof: str = ""
    #: The agent whose chat belongs to the thread: the last one that the desk assigned. A swap does not change it.
    served: str = SEAT_B
    #: With a message in an agent's chat the service merges the thread into no other.
    chat: bool = False
    #: Which thread is merged into this one, what this one was when it was merged itself, and whether that was undone.
    inside: str = ""
    was: str = ""
    apart: bool = False
    #: Whether the Delete of the neighbour is from before the update. Then the next check ends it.
    stale: bool = False
    lag: bool = False
    #: The answer to a finish that is not taken at all.
    blocked: str = ""

    def choices(self):
        if self.state == "open":
            yield from "WwPpDdHTLENb"
            for kind in BETWEEN if self.current else "":
                if kind != "M" or not (self.swap or self.chat or self.inside):
                    yield from ("!" + kind, "+" + kind)
            if not self.swap:
                yield from "QqJ" if self.chat else "QqJg" if self.inside else "QqJMIi"
                yield from "Ss" if self.lead and not self.gone else ""
                yield from "VvKXf" if not self.held and not self.feedback else ""
            else:
                yield from "klh"
            if self.lead and not self.gone:
                yield from "Gnjcz" if self.swap else "GnjAacz"  # What is said during a swap reaches no agent before its end.
                yield from "Oo" if self.unused else ""
                yield from "Y" if self.current or self.loss or self.lost else ""
            yield from "t" if self.held == "T" else ""
            yield from self.buffered
        if self.state == "closed":
            yield from "R" if self.chat or self.inside else "RM"
        if self.state == "merged":
            yield "g"
        yield "Z"
        yield from "BCF" if self.current else ""
        for number, request in enumerate(self.log):
            yield str(number)
            if request.key not in self.admitted:
                continue
            if request.kind in "WP" and self.state == "open":
                yield f"m{number}"  # The same ID from the other device.
                if request.version != self.version:
                    yield f"u{number}"  # The same ID with the state of now.
            if request.kind == "A":
                yield from (f"x{number}", f"y{number}")  # The same message with another ID, and without one.

    def longer(self):
        """What only long orders look at."""
        yield "."
        for both in LATE if self.state == "open" else ():
            if both[1] in self.choices() and (both[0] == "~" or "O" in self.choices() and not self.swap):
                yield both

    # -- the operator's words and other changes

    def hear(self, *, message=False, close=None):
        """A later word of the operator. Whatever was said before it closes nothing any more."""
        self.version += 1
        self.heard, self.lost, self.consent = True, (), close
        if message or close:  # A new message releases the hold. Only an explicit close grants consent.
            self.held = ""

    def hold(self, kind):
        self.hear()
        self.held = kind
        if self.current:
            self.end(KEPT)

    def assign(self, lead, *, swap):
        self.version += 1
        self.lead, self.gone, self.served = lead, False, self.served if swap else lead
        if self.proof == "moved":
            self.proof = "lost"
        elif self.proof == "here":
            self.proof = "moved" if swap else ""

    # -- a finish

    @property
    def valid(self):
        return self.current is not None and self.state == "open" and self.current.version == self.version

    def fresh(self, request):
        """Whether this may be given now for the first time."""
        if self.state != "open":
            return False
        if request.kind == "A":
            source = request.frame[1]["operator_source"]
            return source == self.consent and request.writer == self.lead and not (self.unheard and source == self.word)
        return request.kind == "D" or request.version == self.version

    def waits(self, request, clear):
        return bool(not clear or self.swap or self.lag or not request.operator and (self.held or self.preview))

    def arrive(self, request, clear):
        """The first time that the service hears of this finish. Returns it as it is stored, or None."""
        if self.swap and request.kind == "Q":
            # A placement of before is out of date. One of now hears of the swap before anything else.
            self.blocked = swaps.PENDING if self.fresh(request) else CONFLICT
            return None
        if not self.fresh(request):
            return None
        if self.valid and self.current.operator and not request.operator and self.waits(request, clear):
            self.blocked = BLOCKED  # It would only push out what the operator asked for.
            return None
        if request.operator:
            self.heard, self.lost = True, ()
        if self.current:
            self.end(CONFLICT)
        if request.kind == "A":
            source = request.frame[1]["operator_source"]
            self.version += 1  # Its last words stand in the thread before anything can wait.
            self.words += (request.key,)
            self.credited |= {source} - ({"old"} if self.proof == "lost" else set()) - self.main
            self.owed |= set(self.inputs) - self.credited
            self.consent = None
            self.unused = self.unused and source != self.word
        # What was not taken before is given now, so it belongs to the state of now.
        self.current = request = replace(request, version=self.version)
        self.heard = False
        self.admitted |= {request.key}
        if not self.waits(request, clear):
            self.close()
        return request

    def again(self, request, writer):
        if request.key not in self.admitted and self.current and request.kind == self.current.kind == "A" and (
                request.frame[1]["operator_source"] == self.current.frame[1]["operator_source"]):
            # It was not taken then. Now a finish with the same message of the operator waits, and this is the same one with
            # another ID, as `x` sends it.
            request = self.current
        if request.key not in self.admitted and request.kind in "WPVDQA":
            return self.arrive(request, True)
        if self.valid and self.current.key == request.key and self.current.writer == writer and not self.waits(request, True):
            self.close()

    def end(self, *codes):
        if self.current.operator and not self.heard:
            self.lost = codes
        self.over += ((self.current.key, codes),)
        self.current = None

    def close(self):
        self.done += (self.current.key,)
        self.owed |= set(self.inputs) - self.credited
        self.current, self.lead, self.state, self.loss, self.lost = None, None, "closed", False, ()
        self.preview = self.feedback = self.unused = False
        self.consent = None
        self.version += 1

    def check(self, *, busy=False, fails=False):
        if fails:
            self.end(SOURCE)
        elif self.state == "merged":
            self.end(MERGED, CONFLICT)
        elif not self.valid:
            self.end(CONFLICT)
        elif not self.waits(self.current, not busy):
            self.close()


def snapshot(w):
    conn, t = w.conn, w.t
    job = staffing.open_task(conn, t)
    slot = json.loads(job["finish_intent"]) if job and job["finish_intent"] else {}
    kept, beside = staffing.open_task(conn, w.other), staffing.open_task(conn, w.neighbour)
    rows = w.sql("SELECT * FROM v2_assistant_owed WHERE source_kind='thread' AND state='open' AND source_id LIKE ?", t + ":%").fetchall()
    works = [row["source_id"].partition(":")[2].partition(":") for row in rows]
    return SimpleNamespace(
        owed={key if kind == "request" else json.loads(key)[1] for kind, _, key in works if kind in ("request", "message")},
        duties=json.dumps([tuple(row) for row in rows]),
        credited={row[0] for row in w.sql(f"""SELECT input_identity FROM {tags.ROUTE_TABLE} WHERE stream_id IN (?,?)
            AND answered_by_event_id IS NOT NULL UNION SELECT request_id FROM v2_thread_native_members""", "thread:" + t, w.stream)},
        slot=slot.get("request_id"), task=job and job["task_id"], causes=staffing._causes(job) if job else {},
        kept=staffing._causes(kept) if kept else {},
        done=tuple(row[0] for row in w.sql("""SELECT d.request_id FROM v2_thread_lifecycle_events d JOIN v2_thread_events e
            USING(sequence) WHERE e.thread_id=? AND operation='finished' ORDER BY sequence""", t)),
        decisions=dict(tuple(row) for row in w.sql("SELECT request_id,refused FROM v2_thread_finish_decisions WHERE thread_id=?", t)),
        words=tuple(row[0].split(":", 2)[2] for row in w.sql(f"""SELECT publication_key FROM {tags.PUBLICATION_TABLE}
            WHERE publication_key LIKE 'thread-final:%' ORDER BY rowid""")),
        receipts={row[0] for row in w.sql("SELECT request_id FROM v2_thread_review_answers WHERE outcome='closed'")},
        archives={row[0] for row in w.sql("SELECT request_id FROM v2_thread_archives WHERE thread_id=?", t)},
        state={"finished": "closed", "merge_undo_finished": "closed", "merged": "merged"}.get(lifecycle._latest_state(conn, t)["operation"], "open"),
        held=bool(review._kept_open(review._record(conn, t))), neighbour=w.rows(w.neighbour), titles=w.titles,
        beside=staffing._causes(beside) if beside else {})


async def invoke(w, frame, clear, writer=None):
    try:
        result = await w.call(frame, clear, writer)
        return result.get("wait_code") or "ok"
    except ValueError as exc:
        return str(exc).split(":")[0]


def answer_key(w, frame):
    """Of a review the service makes the ID. Only that is read here. `errors` checks what stands behind it."""
    kind, args = frame
    if kind in "QV":
        path, value, said, words = (("$.reason", args["review"]["reason"], "$.reason", args["review"]["reason"]) if kind == "Q" else
                                    ("$.answer.request_id", args["request_id"], "$.evidence", "Operator answer " + args["request_id"]))
        row = w.sql("""SELECT request_id FROM v2_thread_finish_decisions WHERE json_extract(intent_json,?)=?
            UNION SELECT request_id FROM v2_thread_lifecycle_events WHERE json_extract(decision_json,?)=?""",
            path, value, said, words).fetchone()
        return row[0] if row else "missing"
    return ("archive:" if kind in "WP" else "") + args["request_id"]


def subject(w, m, source):
    """The name of a close message in the command of the agent."""
    return w.old if source == "old" else ("operator_message", w.stream if source in m.main else "thread:" + w.t, source)


async def finish(w, m, e, key):
    kind, writer = {"O": "A"}.get(e.upper(), e.upper()), None
    if e in w.buffer:
        frame, m.buffered = w.buffer[e], m.buffered.replace(e, "")
    elif kind == "V":
        frame = w.preview("V", key)
        m.preview = True
    elif kind == "A":
        source = m.word if e in "Oo" else "input-" + key
        if e in "Aa":
            await w.call(w.say(source, "Close this and yourself"))
            m.inputs += (source,)
            m.hear(close=source)
        writer = m.lead
        frame = w.frame("A", key, source, subject(w, m, source))
    else:
        frame = w.frame(kind, key)
    version = 0 if e in w.buffer else m.version
    clear = e.islower() or e == "U"
    result = await invoke(w, frame, clear, writer)
    request = Request(frame, writer, answer_key(w, frame), version)
    m.log += (m.arrive(request, clear) or request,)
    return result


async def step(w, m, e, key):
    """Do this in the service and say in the model what has to follow from it."""
    m = replace(m, blocked="")
    lag, m.lag = m.lag, bool(w.unfiled)
    w.clock += 0.001
    late, result = w.unfiled, ""
    m.stale = m.stale and not (e in "BCF" or e[0] in "!+")
    if e in FINISHES:
        result = await finish(w, m, e, key)
    elif e in ("H", "T", "L"):
        extra = dict(keep_open=e == "H") if e != "T" else dict(
            keep_open_until=tags.timestamp(datetime.now(timezone.utc) + timedelta(seconds=2400)))
        frame = e, w.placement(**extra)
        await w.call(frame)
        m.log += (Request(frame),)
        if e == "L":
            m.held = ""
        else:
            m.hold(e)
    elif e in ("K", "X", "f"):
        frame = w.preview(e, key)
        m.preview = True
        await w.call(frame)
        m.log += (Request(frame),)
        if e == "K":
            m.hold(e)
        else:
            m.hear()
            m.feedback = m.feedback or e == "f"
    elif e == "t":
        w.sql("UPDATE v2_thread_reviews SET keep_open_until='2025-01-01T00:00:00Z' WHERE thread_id=?", w.t)
        m.held = ""
    elif e == "E":
        w.place()
    elif e == "N":
        frame = w.say("later-" + key, "One more question")
        await w.call(frame)
        m.log += (Request(frame),)
        m.inputs += ("later-" + key,)
        m.hear(message=True)
    elif e == "b":
        w.tell_desk("later-" + key, "One more question")
        m.main |= {"later-" + key}
        m.hear(message=True)
    elif e in ("c", "z"):
        m.word, m.unused, m.unheard = "input-" + key, True, bool(m.swap)
        if e == "c":
            await w.call(w.say(m.word, "Close this and yourself"))
            m.inputs += (m.word,)
        else:
            w.tell_desk(m.word, "Close that thread and its agent")
            m.main |= {m.word}
        m.hear(close=m.word)
    elif e in ("n", "j"):
        w.send("later-" + key)
        if e == "n":
            w.file()
        if m.served == m.lead:
            m.inputs += ("later-" + key,)
            m.chat = True
        m.hear(message=e == "n" and m.served == m.lead)
    elif e in ("S", "s"):
        frame = e, dict(thread_id=w.t, request_id=key, target=another(), prompt="Look again at " + key)
        await w.call(frame)
        m.log += (Request(frame),)
        m.swap = e
        if e == "S":
            m.hear()
    elif e == "h":
        w.move("confirming")
        w.send("later-" + key, w.successor())
        w.file()
        m.hear()  # It counts at once, whether that agent ever leads or not.
    elif e == "k":
        w.fail()
        if m.swap == "S":  # The words that no new agent will read.
            m.said += ([r for r in m.log if r.kind == "S"][-1].frame[1]["prompt"],)
        m.swap, m.unheard = "", False
    elif e == "l":
        lead, prompt = await w.land(operator=m.swap == "S")
        m.assign(lead, swap=True)
        if m.swap == "S":
            m.inputs += (prompt,)
            m.hear(message=True)
        m.swap, m.unheard = "", False
    elif e == "J":
        w.change("lead.set", key)
        m.assign(w.lead()["stream_id"], swap=False)
        w.alive(m.lead)
    elif e == "G":
        w.alive(m.lead, False)
        assert leads.gone(w.conn, w.lead())
        staffing.require_task(w.conn, w.t, staffing.LOSS)
        m.loss = m.gone = True
    elif e == "Y":
        if task := staffing.open_task(w.conn, w.t):
            ready = staffing._ready_key(task, leads.current_assignment(w.conn, w.t))
            staffing.confirm_ready(w.conn, w.t, m.lead, ready, "proof-" + m.lead, w.desk)
        m.loss, m.lost = False, ()  # The desk has read the task and goes on.
    elif e == "M" and m.state == "closed" and m.main:
        # These orders still owe a separate answer to the preview. Check that the
        # ledger guard lists exactly the unanswered inputs and preserves the filing.
        filing = duties.open_item(w.conn, w.stream, w.t, "file:" + w.t)
        assert filing and m.main <= set(duties.ids(filing))
        assert "preview" in m.owed

        def guard(conn, thread, filings=None):
            review.guard_close(conn, w.l, thread, "operator:fixture", filings=filings)

        with pytest.raises(ValueError, match="^thread_close_unsettled: ") as refused:
            w.change("merge", key, w.t, w.other, guard=guard)
        result = str(refused.value)
        prefix = f"{review.UNSETTLED}: {w.t} messages not saved "
        assert result.startswith(prefix) and set(result[len(prefix):].split(", ")) == set(m.owed)
        assert dict(duties.open_item(w.conn, w.stream, w.t, "file:" + w.t)) == dict(filing)
        m.blocked = result
    elif e in ("M", "I", "i"):
        w.change("merge", key, *{"M": (w.t, w.other), "I": (w.done, w.t), "i": (w.other, w.t)}[e])
        m.version += 1
        m.consent = None
        if e == "M":
            m.lead, m.gone, m.was, m.state = None, False, m.state, "merged"
        else:
            m.inside = e
    elif e == "g":  # What was said about the threads together says nothing about one of them.
        w.change("merge.undo", key, *{"I": (w.done, w.t), "i": (w.other, w.t)}.get(m.inside, (w.t, w.other)))
        m.version += 1
        m.consent = None
        if m.inside:
            m.inside = ""
        else:
            m.state, m.apart, m.loss = m.was, True, False
    elif e == ".":
        w.clock += 1.5
    elif e == "R":
        w.change("reopen", key)
        m.version += 1
        m.state = "open"
    elif e == "Z":
        w.restart()
    elif e in ("B", "C", "F"):
        await w.check(busy=e == "B", fails=e == "F")
        m.check(busy=e == "B", fails=e == "F")
    elif e[0] in "~^":
        writer, source, version = None if e[0] == "~" else m.lead, m.word, m.version
        frame = w.frame("W", key) if e[0] == "~" else w.frame("A", key, source, subject(w, m, source))

        async def between():
            nonlocal m
            m, _ = await step(w, m, e[1], key + "-between")
        w.between = between
        result = await invoke(w, frame, True, writer)
        if w.between or w.before_write:  # It was refused before it read anything.
            w.between = w.before_write = None
            await between()
        request = Request(frame, writer, answer_key(w, frame), version)
        m.log += (m.arrive(request, True) or request,)
    elif e[0] in "!+":
        first, fails = m.current, e[0] == "!"

        async def between():
            nonlocal m
            m, _ = await step(w, m, e[1], key)
        await w.check(fails=fails, between=between)
        if m.current and m.current.key == first.key:
            m.blocked = ""
            if fails and (m.heard or not m.valid):
                m.end(SOURCE, CONFLICT, MERGED)
            else:
                m.check(fails=fails)
    else:
        number = int(e[-1])
        r = m.log[number]
        frame, writer = r.frame, r.writer
        if e[0] == "m":
            return m, await invoke(w, (frame[0].translate({80: 87, 87: 80}), frame[1]), True)
        if e[0] == "u":
            return m, await invoke(w, w.frame(*(frame[0], frame[1]["request_id"])), True)
        if e[0] in "xy":
            args = {name: value for name, value in frame[1].items() if name != "request_id"}
            frame = "A", dict(args, request_id="alias-" + key) if e[0] == "x" else args
            writer = m.lead or writer
        result = await invoke(w, frame, True, writer)
        if r.key not in m.admitted and r.kind in "WPVDQA":
            r = replace(r, key=answer_key(w, frame))
        if stored := m.again(r, writer):
            m.log = (*m.log[:number], stored, *m.log[number + 1:])
    if late and w.unfiled:  # The pass that was behind comes after the next action.
        rest = w.unfiled[len(late):]
        w.unfiled = late
        w.file()
        w.unfiled = rest
        if e not in ("H", "T", "K") and any(identity in m.inputs for _, identity in late):
            # Filing a delayed chat message releases only a hold older than its admission.
            m.held = ""
    m.lag = bool(w.unfiled)
    return m, result


def named(causes, title, codes):
    """Whether the task says that the operator's finish of this thread ended, and why."""
    return any(one.get("deleted") and one.get("title") == title and one.get("refused") in codes
               for one in causes.get("ended", {}).get("asked", ()))


def errors(before, after, old, m, e, result):
    wrong = []

    def rule(name, holds):
        if not holds:
            wrong.append(name)

    if after.done != m.done or after.state != m.state:
        wrong.append("unauthorized close" if len(after.done) > len(m.done) else "missing or wrong close")
    rule("the hold is not as the operator left it", after.held == bool(m.held))
    rule("wrong credit", after.credited == m.credited)
    rule("wrong duties of the desk", after.owed == m.owed)
    rule("wrong last words", after.words == m.words)
    requests = {r.key: r for r in m.log}
    rule("wrong receipt of the preview", after.receipts == {
        requests[key].frame[1]["request_id"] for key in m.done if requests[key].kind == "V"})
    rule("wrong receipt of a close", after.archives == {key.removeprefix("archive:") for key in m.done})
    rule("wrong finish waits", after.slot == (m.current.key if m.current else None))
    rule("a finish waits that is done", not after.slot or after.slot not in after.done)
    rule("a refused finish succeeded", not set(after.done) & {key for key, code in after.decisions.items() if code})
    if m.current:
        rule("wrong task", after.task and staffing.FINISH in after.causes and (not old.current or before.task == after.task))
    if m.loss and m.state == "open":
        rule("the lost agent is forgotten", staffing.LOSS in after.causes)
    if after.slot:
        rule("an old refusal stands at a new finish", not after.causes.get(staffing.FINISH, {}).get("refused"))
    rule("a refusal was changed", all(after.decisions.get(key) == code for key, code in before.decisions.items() if code))
    rule("a replaced finish is still usable",
         {key for key, code in after.decisions.items() if not code and key not in after.done} == {after.slot} - {None})
    rule("wrong reason of a refusal", all(after.decisions.get(key) in codes for key, codes in m.over))
    if e[0] in "mu":
        rule("a changed request was accepted", result not in ("ok", "thread_review_busy"))
    if e[-1].isdigit() and (r := old.log[int(e[-1])]).kind in "WPVDQA":
        if r.key in old.admitted and r.key not in old.done and (not old.current or r.key != old.current.key):
            # A placement hears of a running swap before anything else. That is no wait of its own.
            rule("a finished request was accepted", result != "ok" and result not in lifecycle.WAITS.keys() - {KEPT, swaps.PENDING})
    if (e in FINISHES or e[0] in "~^") and m.admitted == old.admitted and not m.blocked:
        rule("an earlier word was accepted", result not in ("ok", "thread_review_busy"))
    if m.blocked:
        rule("the answer does not say why the finish was not taken", e[0] in "!+" or result == m.blocked)
        rule("a finish that was not taken left something behind", e[0] in "!+" or before.all == after.all)
    if m.lost and m.state != "closed":
        rule("a Delete ended and no task says so",
             m.state != "merged" and named(after.causes, after.titles[0], m.lost)
             or (m.state == "merged" or m.apart) and named(after.kept, after.titles[0], m.lost))
    if m.state == "merged":
        rule("the Delete that had ended in the surviving thread is forgotten", named(after.kept, after.titles[1], (SOURCE,)))
    if m.state == "closed":
        rule("the words of a swap are lost", all(words in after.duties for words in m.said))
    if old.stale and not m.stale:
        rule("a Delete of another thread from before the update goes on", not after.neighbour["intent"] and
             named(after.beside, after.titles[2], (CONFLICT,)) and all(row[-1] for row in after.neighbour["decisions"]))
        rule("another thread was changed", all(after.neighbour[name] == before.neighbour[name] for name in (
            "history", "review", "duties", "words", "members", "answered")))
    else:
        rule("another thread was changed", after.neighbour == before.neighbour)
    return wrong


class Walk:
    """Runs orders and counts them. An order that breaks a rule is counted once and not continued."""

    def __init__(self, w, model):
        self.w, self.model, self.began = w, model, monotonic()
        self.totals, self.first, self.examples = Counter(), Counter(), {}

    def look(self):
        found = snapshot(self.w)
        found.all = self.w.rows(self.w.t)
        return found

    async def act(self, m, before, path, e, *, loud=False):
        name = " ".join([*path, e])
        try:
            new, result = await step(self.w, m, e, "r" + str(len(path)))
        except Exception as exc:
            raise AssertionError(f"The order {name} cannot run") from exc
        after = self.look()
        wrong = errors(before, after, m, new, e, result)
        if loud:
            print(name, f"({ACTIONS.get(e, ACTIONS.get(e[-1], 'again'))})", result, after.state, after.slot, after.done,
                  after.decisions, after.causes, after.kept, wrong, flush=True)
        self.totals["orders"] += 1
        self.totals[f"length {len(path) + 1}"] += 1
        if wrong:
            self.totals["failed"] += 1
            self.first[wrong[0]] += 1
            for rule in wrong:
                if rule not in self.examples or len(name) < len(self.examples[rule]):
                    self.examples[rule] = name
        return new, after, not wrong

    @contextmanager
    def branch(self):
        w = self.w
        saved = w.l, w.now, w.unfiled, w.clock
        with w.conn.point("prefix", revert=True):
            yield
        w.l, w.now, w.unfiled, w.clock = saved

    async def all(self, first, depth, m=None, before=None, path=()):
        m, before = m or self.model, before or self.look()
        for e in list(m.choices()):
            if path or first is None or e in first:
                with self.branch():
                    new, after, good = await self.act(m, before, path, e)
                    if good and len(path) + 1 < depth:
                        await self.all(first, depth, new, after, (*path, e))

    async def random(self, seed, count):
        for number in range(count):
            pick = random.Random(f"{seed}:{number}")
            with self.branch():
                m, before, path = self.model, self.look(), ()
                for _ in range(pick.randint(5, 10)):
                    # Repeats are many and an end leaves little to do, so each of them comes up less often.
                    choices = [*m.choices(), *m.longer()]
                    weights = [0.3 if e[-1].isdigit() or e[0] in "!+~^" else 0.2 if e in "MwpdqavoUer" else 1 for e in choices]
                    e, = pick.choices(choices, weights)
                    m, before, good = await self.act(m, before, path, e)
                    path += (e,)
                    if not good:
                        break
            self.totals["random orders"] += 1

    async def named(self, order):
        with self.branch():
            m, before, path = self.model, self.look(), ()
            for e in TOKEN.findall(order):
                assert e in [*m.choices(), *m.longer()], f"{e} is not possible after {' '.join(path)}"
                m, before, _ = await self.act(m, before, path, e, loud=True)
                path += (e,)

    def report(self):
        return dict(totals=self.totals, first=self.first, examples=self.examples, seconds=round(monotonic() - self.began, 1))


async def world(fix, start, monkeypatch):
    h = fix.h
    desk = fix.auth(SEAT_A)
    other, neighbour, done = [await opened(h, title) for title in ("Survivor", "Neighbour", "Finished")]
    await rpc(h, "thread.lead.set", desk, thread_id=h.thread, stream=SEAT_B)  # Set by the desk it also gets a chat.
    for seat in STARTED:
        h.gen[seat] = (await h.sessions.open(*seat.split(":"), provider="claude", pane_status="pane_alive"))["session_generation"]
    for seat in (SEAT_B, SENDER, *STARTED):
        await fix.tells(seat, "proof-" + seat)
    await rpc(h, APPEND, thread_id=h.thread, request_id="preview", input="Show first")
    conn = sqlite3.connect(":memory:", factory=Branch, check_same_thread=False, cached_statements=2048)
    conn.row_factory = sqlite3.Row
    await fix.read(lambda source: source.backup(conn))
    # What follows in the file is only a model for the messages in memory.
    letters = {}
    install_transcript(h, monkeypatch)
    for seat in (SEAT_B, SENDER, *STARTED):
        if seat not in STARTED:  # An agent of a swap gets no chat in the thread.
            await rpc(h, "thread.lead.set", desk, thread_id=h.thread, stream=seat)
        sent = await h.server._on_send(dict(type="send", to_stream_id=seat, request_id="letter", optimistic_id="letter-shown",
                                            text="Question letter", _auth_context=OPERATOR))
        assert sent["submission_confirmed"]

        def read(source):
            saved = [dict(row) for row in source.execute("SELECT * FROM v2_send_receipts WHERE to_stream_id=? ORDER BY rowid", (seat,))]
            event = dict(source.execute("SELECT * FROM session_event_tail WHERE stream_id=? AND json_extract(event_json,'$.kind')='USER' "
                                        "ORDER BY event_id DESC LIMIT 1", (seat,)).fetchone())
            text = json.dumps([saved, event])
            for name, value in {sent["receipt_id"]: "receipt-of-letter", event["event_ts"]: "time-of-letter",
                                saved[0]["wire_digest"]: "digest-of-letter"}.items():
                text = text.replace(name, value)
            saved, event = json.loads(text)
            return saved, dict(event, identity="native-letter")
        letters[seat] = await fix.read(read)
    await h.composite.accept_input(dict(message="Main letter", optimistic_id="letter", request_id="letter-sent"),
                                   operator_principal="operator:fixture", operator_admission=lambda: "operator:fixture")

    def read_main(source):
        route = dict(source.execute(f"SELECT * FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity='letter'",
                                    (h.composite.config.stream_id,)).fetchone())
        receipt = dict(source.execute(f"SELECT * FROM {tags.RECEIPT_TABLE} WHERE request_id='letter-sent'").fetchone())
        event = dict(source.execute("SELECT * FROM session_event_tail WHERE event_id=?", (route["event_id"],)).fetchone())
        text = json.dumps([route, receipt, event])
        for name, value in {route["route_id"]: "route-of-letter", route["dispatch_id"] or "-none-": "dispatch-of-letter",
                            receipt["receipt_id"]: "receipt-of-letter", receipt["created_at"]: "time-of-letter"}.items():
            text = text.replace(name, value)
        return json.loads(text)
    letters["main"] = await fix.read(read_main)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("UPDATE v2_send_receipt_sequence SET archive_path=''")
    conn.execute("UPDATE v2_tell_deliveries SET created_at=2000000000 WHERE tell_id LIKE 'proof-%'")
    path = str(Path("questions.db").resolve())
    questions = NotificationStore(path)
    monkeypatch.setattr(tags, "open_questions", lambda path: nullcontext(questions._conn))
    w = World(fix, conn, other, neighbour, done, letters, path, monkeypatch)
    w.questions = questions
    for thread in (other, neighbour):  # The one of the surviving thread has ended, the other one waits.
        shown = registry._show(conn, w.stream, thread)
        with pytest.raises(ValueError, match="thread_review_busy"):
            await archive.request(w.l, dict(thread_id=thread, request_id="own-" + thread, expected_revision=shown["revision"],
                                            expected_lead=None), client("W"))
        if thread == other:
            await w.check(fails=True)
    await w.call(("W", dict(thread_id=done, request_id="own-" + done, expected_revision=registry.revision(conn, done),
                            expected_lead=None)), True)
    if start == "chat":
        w.send("old")
        w.file()
        w.old = "direct_message", SEAT_B, "old"
    elif start == "main":
        w.tell_desk("old", "Close that thread and its agent")
        w.old = "operator_message", w.stream, "old"
    else:
        await w.call(w.say("old", "Close both"))
        w.old = "operator_message", "thread:" + w.t, "old"
    model = Model(chat=start == "chat", proof="here" if start == "chat" else "", main=frozenset({"old"} if start == "main" else ()),
                  inputs=("preview",) if start == "main" else ("preview", "old"))
    old = "DELETE FROM v2_thread_finish_decisions WHERE thread_id IN (?,'')", w.t  # The empty ID marks the update.
    if start in ("legacy", "plain"):
        w.sql(*old)
    w.buffer = dict(U=w.frame("W", "buffered"), e=w.frame("Q", "buffered"))
    if start in ("legacy", "plain"):
        # What the older version left. The frames above still fit there, whatever came after them.
        if start == "legacy":
            w.place(keep_open=True)
            w.place(keep_open=False)
        else:
            w.buffer["r"] = w.preview("V", "buffered")
            model.preview, model.buffered = True, "Uer"
        w.sql(*old)
        w.restart()
        # The update changes every thread once, so no frame of before fits any more. No card or message of before closes either.
        model.consent, model.version, model.stale = None, 1, True
    return w, model


@pytest.mark.parametrize("order", ["H n D", "K N D"])
def test_printed_finish_after_a_message_releases_a_hold(tmp_path, monkeypatch, order):
    from sessions import VerbError
    from test_thread_task_commands import lines, run

    async def scenario(fix):
        w, model = await world(fix, "thread", monkeypatch)
        hold, message, _ = order.split()
        model, _ = await step(w, model, hold, "hold")
        assert snapshot(w).held
        staffing.require_task(w.conn, w.t, staffing.LOSS)
        [finish] = [line for task in staffing.due(w.conn, w.l, SEAT_A) if task["thread_id"] == w.t
                    for line in lines(task["text"], "finish")]
        await step(w, model, message, "new")
        after = snapshot(w)
        assert not after.held and after.state == "open" and not after.slot
        with pytest.raises(VerbError, match=CONFLICT):
            await run(SimpleNamespace(ledger=w.l, gen=fix.h.gen), monkeypatch, finish)
        assert snapshot(w) == after

    case(tmp_path, monkeypatch, scenario, lead=False)


#: Longer orders that the complete run of three cannot reach. Each of them was once wrong, in the service or in the model.
LONGER = ["s l n J o", "s l n . J o", "s l j J O", "s l n s l O", "s l j Z J O", "J s l n J O", "s l s l j A", "S l s l j D C",
          "P Q S 1", "P Q s 1", "f W Z q F s 2", "Q L V d f 3 4 C", "S k w", "G H U", "s e",
          "W O Y F O 1", "W O Y F O N 1", "W O Y F O J 1",
          "s l s h l w", "s h . l o", "s h . l J O", "s h c . l o", "S c h . l o", "s h k o", "S c O k o", "b z o", "z b o", "z s . l o"]
#: The same with a merge, which is not possible once a message stands in an agent's chat.
MERGES = ["I c g o", "i c g o", "I c g c o", "I W g C", "M g J o", "W M g C"]


def parts():
    """What this run looks at. The command gives its own parts, one for each of its workers."""
    if given := os.environ.get("FINISH_ORDERS"):
        return json.loads(given)
    groups = ["WwPp", "DdQq", "HTLEN", "bz", "njSsJ", "MGAacZ", "OoVvUer", "KXf", "Ii"]
    return [dict(start=start, first=first, depth=3 if start == "thread" else 2) for start in STARTS for first in groups
            if (start, first) != ("chat", "Ii")] + [
        dict(start=start, orders=LONGER + MERGES * (start != "chat")) for start in STARTS]


@pytest.mark.parametrize("part", parts(), ids=lambda part: "-".join(str(value) for value in part.values())[:40])
def test_every_order_ends_as_the_operator_said(tmp_path, monkeypatch, part) -> None:
    async def scenario(fix):
        walk = Walk(*await world(fix, part["start"], monkeypatch))
        for order in part.get("orders", ()):
            await walk.named(order)
        if part.get("first"):
            await walk.all(part["first"], part["depth"])
        if part.get("random"):
            await walk.random(part["seed"], part["random"])
        found = walk.report()
        print("FINISH ORDERS " + json.dumps(found, sort_keys=True), flush=True)
        assert found["totals"]["orders"] and not found["totals"]["failed"], json.dumps(found, sort_keys=True, indent=1)
    case(tmp_path, monkeypatch, scenario, lead=False)
