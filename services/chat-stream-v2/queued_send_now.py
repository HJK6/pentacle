"""Receipt-bound operator Send now through the Claude native shortcut.

Control state uses the existing durable kv store. Original send receipts are immutable.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from pathlib import Path
from datetime import datetime

from boot_ready import claude_composer_empty, prompt_in_native_queue
from commit_wake import CommitWake
from sessions import VerbError
from store import QUEUED_SEND_NOW_RUNNABLE

log = logging.getLogger("chat_streamd_v2.queued_send_now")

PREFIX = "queued-send-now.operation."
IDLE_SCAN_INTERVAL_S = 30.0
PINS = {
    "claude": ("2.1.312 (Claude Code)", "6b5ec691195e551b02c41df9f7d723f4ea61eaa03c2df90acefe3736f1aeb620"),
}
TERMINAL = {"completed", "cancelled", "indeterminate"}


def route_for(row, local_host, peers=None):
    binding = row.get("account_binding") or {}
    provider = row.get("provider")
    remote = row.get("host") != local_host
    if remote:
        machine = (peers or {}).get(row.get("host"))
        if machine is None or machine.name != row.get("host") or machine.is_local:
            return None
        pins = {name: (version, digest)
                for name, version, digest in machine.queued_send_now_qualifications}
        pin = pins.get(provider)
    else:
        pin = PINS.get(provider)
    if (not isinstance(binding, dict) or provider != "claude" or pin is None
            or (binding.get("version"), binding.get("executable_sha256")) != pin
            or (remote and (binding.get("host") != row.get("host")
                            or binding.get("provider") != provider))):
        return None
    return "claude-native"


def claude_queue_composer_empty(styled_pane):
    """Distinguish the pinned native dim placeholder from identical typed text.

    Only the observed queue placeholder is admitted, and only when every text
    character is SGR-dim. Unknown placeholder/chrome remains fail-closed.
    """
    sgr = re.compile(r"\x1b\[([0-9;]*)m")
    lines, dim_lines = [], []
    dim = False
    for line in styled_pane.splitlines():
        text, mask, start = "", [], 0
        for match in sgr.finditer(line):
            chunk = line[start:match.start()]
            text += chunk; mask.extend([dim] * len(chunk))
            codes = [int(c) if c else 0 for c in match.group(1).split(";")]
            # Skip extended foreground/background operands (a color index of
            # 2 is a palette value, never the dim attribute).
            i = 0
            while i < len(codes):
                code = codes[i]
                if code in {38, 48, 58} and i + 1 < len(codes):
                    i += 3 if codes[i + 1] == 5 else 5
                    continue
                if code in {0, 22}: dim = False
                elif code == 2: dim = True
                i += 1
            start = match.end()
        chunk = line[start:]; text += chunk; mask.extend([dim] * len(chunk))
        if "\x1b" in text: return False
        lines.append(text); dim_lines.append(mask)
    caret = next((i for i in range(len(lines)-1, -1, -1) if lines[i].strip().startswith("❯")), None)
    if caret is None: return False
    line = lines[caret]; content = line.strip().removeprefix("❯").strip()
    if content:
        if content != "Press up to edit queued messages": return False
        offset = line.index(content)
        if not all(dim_lines[caret][j] for j in range(offset, len(line)) if not line[j].isspace()): return False
        lines[caret] = "❯"
    # Native paste-expansion hint replaces the permission footer briefly. It
    # is chrome only below the composer box's lower divider.
    below_divider = False
    for i in range(caret + 1, len(lines)):
        stripped = lines[i].strip()
        if stripped and set(stripped) == {"─"}: below_divider = True
        elif below_divider and (stripped in {"paste again to expand", "Ctrl+Y to paste deleted text"}
                or re.fullmatch(r"paste again to expand\s+Ctrl\+Y to paste deleted text", stripped)):
            lines[i] = ""
    return claude_composer_empty("\n".join(lines))


def possible_native_intake(receipt, candidates):
    """A possible duplicate is a refusal, never proof assigning a USER row."""
    def epoch(value):
        try: return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, OverflowError): return None
    admission = epoch(receipt.get("first_created_at"))
    for candidate in candidates:
        observed = epoch(candidate.get("timestamp"))
        if ((admission is None or observed is None or observed >= admission)
                and candidate.get("wire_digest") in {None, receipt.get("wire_digest")}):
            return True
    return False



class QueuedSendNow:
    def __init__(self, store, sessions, comms, tmux, *, owner=None, verify_executable=None, source_snapshot=None, clock=None):
        self.store, self.sessions, self.comms, self.tmux = store, sessions, comms, tmux
        self.owner = owner or str(uuid.uuid4())
        self.clock = clock or time.time
        self.verify_executable = verify_executable or self._verify_executable
        self.source_snapshot = source_snapshot or self._source_snapshot
        self.reconcile_task = None
        # The reconciler already owns boot and idle recovery for this feature.
        self.commit_wake = CommitWake(boot=False)
        self.closed = False
        self.tick_lock = asyncio.Lock()
        self.scan_offset = 0
        self.may_have_work = True
        self.next_scan_at = 0.0

    async def _peer_tmux(self, row):
        if row["host"] == self.sessions.local_host:
            return self.tmux
        hosts = getattr(self.comms, "hosts", None)
        if hosts is None or row["host"] not in hosts.peers or hosts.is_local(row["host"]):
            raise VerbError("unsupported_host", "Selected remote host is not configured")
        await hosts.ensure_reachable(row["host"], "queued_send_now")
        return hosts.tmux_for(row["host"])

    async def _remote_snapshot(self, row):
        await self._peer_tmux(row)  # Exclude Hosts' unknown-peer local fallback.
        from queued_send_now_probe import program
        fields = ("host", "session_name", "provider", "status", "session_generation",
                  "pane_pid", "account_binding", "observer_binding", "claude_session_id")
        expected = {key: row.get(key) for key in fields}
        try:
            rc, output = await self.comms.hosts.run_command(row["host"], "python3", "-c",
                program(), json.dumps(expected), timeout=12.0)
            if rc or len(output) > 262144:
                return None
            result = json.loads(output)
            return result if isinstance(result, dict) and result.get("ok") is True else None
        except (OSError, ValueError, TypeError, asyncio.TimeoutError):
            return None

    async def _verify_executable(self, row):
        if row["host"] != self.sessions.local_host:
            return await self._remote_snapshot(row) is not None
        binding = row.get("account_binding") or {}
        def verify():
            try:
                with Path(binding["executable"]).open("rb") as source:
                    return hashlib.file_digest(source, "sha256").hexdigest() == binding["executable_sha256"]
            except (OSError, KeyError):
                return False
        return await asyncio.to_thread(verify)

    async def _source_snapshot(self, row):
        if row["host"] != self.sessions.local_host:
            return await self._remote_snapshot(row)
        from ingest import Ingest
        async def discard(_frame): pass
        async def observe():
            observer = Ingest(self.store, self.sessions, self.tmux, discard,
                local_host=self.sessions.local_host, recent_limit=500)
            root = await observer._provider_root(row, row["session_name"])
            if root is None: return None
            return {"pane_identity": list(root)}
        try: return await asyncio.wait_for(observe(), timeout=4.0)
        except (asyncio.TimeoutError, OSError): return None

    async def _record(self, key, create=None, *, expected=None, update=None):
        def operation(conn):
            with conn:
                row = conn.execute("SELECT v FROM kv WHERE k=?", (PREFIX + key,)).fetchone()
                value = json.loads(row[0]) if row else None
                if value is None and create is not None:
                    conn.execute("INSERT INTO kv(k,v) VALUES(?,?)", (PREFIX + key, json.dumps(create)))
                    return create, True
                if value is not None and update is not None and (expected is None or value["state"] in expected):
                    value.update(update)
                    conn.execute("UPDATE kv SET v=? WHERE k=?", (json.dumps(value), PREFIX + key))
                    return value, True
                return value, False
        value, changed = await self.store.submit(operation)
        if changed and value["state"] not in TERMINAL:
            self.may_have_work = True
        return value, changed

    async def _events(self, sid):
        # Query retained authoritative history, not a bounded arrival-order tail.
        def operation(conn):
            host, name = self.sessions.split(sid)
            row = conn.execute("SELECT created_at FROM sessions WHERE host=? AND session_name=? AND status='open'", (host, name)).fetchone()
            if not row:
                return []
            rows = conn.execute("SELECT event_id,event_json FROM session_event_tail WHERE stream_id=? AND session_created_at=? AND (json_extract(event_json,'$.kind') IN ('USER','TELL') OR json_extract(event_json,'$.raw.subtype') IN ('provider-turn-control','provider-turn-error')) ORDER BY event_id", (sid, row[0])).fetchall()
            return [{**json.loads(row[1]), "daemon_seq": row[0]} for row in rows]
        return await self.store.submit(operation)

    @staticmethod
    def _intake(events, original_request_id):
        return next((e for e in events if e.get("kind") in {"USER", "TELL"}
                     and e.get("client_origin") is not True and e.get("request_id") == original_request_id), None)

    @staticmethod
    def _reply(msg, operation=None, *, reason=None):
        if (operation or {}).get("state") == "indeterminate":
            return {"type": "send.interrupt.error", "request_id": msg.get("request_id"),
                "error_code": "queued_send_now_indeterminate", "error": "Send now is awaiting native confirmation"}
        reply = {"type": "send.interrupt.ok", "request_id": msg.get("request_id"), "landed": False,
                 "confirm": "coalesced" if reason else "interrupt_unconfirmed",
                 "coalesced": bool(reason), "queued_now_state": (operation or {}).get("state", reason),
                 "queued_now_route": (operation or {}).get("route")}
        if reply["queued_now_route"] != "claude-native":
            reply["interrupted"] = False
        return reply

    @staticmethod
    def operation_key(sid, generation, request):
        return hashlib.sha256(json.dumps([sid, generation, request]).encode()).hexdigest()

    async def bind_receipt_locked(self, sid, generation, request, receipt_id):
        # Called only after Comms observes native queue ownership while holding
        # the existing lifecycle and input locks. Seconds-resolution timestamps
        # cannot bind a receipt across close/reopen of the same pane name.
        key = self.operation_key(sid, generation, request)
        return await self._record(key, {"key": key, "stream_id": sid,
            "generation": generation, "original_request_id": request,
            "receipt_id": receipt_id, "state": "queued", "created_at": time.time()})

    async def send(self, msg):
        host, name = str(msg.get("host") or ""), str(msg.get("session_name") or "")
        sid = f"{host}:{name}"
        descriptor = msg.get("queued_send_now")
        auth = msg.get("_auth_context") or {}
        if not auth.get("operator_authenticated") or not isinstance(descriptor, dict):
            raise VerbError("queued_send_now_denied", "Operator queued action required")
        request = str(descriptor.get("original_request_id") or "")
        optimistic = str(descriptor.get("optimistic_id") or "")
        generation = str(msg.get("expected_session_generation") or "")
        if not all([host, name, request, optimistic, generation]):
            raise VerbError("queued_send_now_identity_required", "Selected queued identity required")
        from thread_chat import input_guard, check_operator
        actor = self.comms._send_provenance(msg)[1]
        async with (self.sessions._lifecycle_lock(host, name), self.comms._pane_input_lock(sid),
                    input_guard(self.comms, sid, request, actor, queued=True) as chat):
            row = await self.store.fetch_session(host, name) or {}
            if row.get("status") != "open" or row.get("session_generation") != generation:
                raise VerbError("stale_session_generation", "Selected generation changed")
            route = route_for(row, self.sessions.local_host,
                getattr(getattr(self.comms, "hosts", None), "peers", None))
            if not route:
                raise VerbError("queued_send_now_unsupported", "Provider executable is not qualified for Send now")
            tmux = await self._peer_tmux(row)
            if not await self.verify_executable(row):
                raise VerbError("queued_send_now_unsupported", "Provider executable is not qualified for Send now")
            account_runtime = getattr(self.comms, "account_runtime", None)
            if account_runtime is not None:
                from provider_accounts import AccountError
                try: await account_runtime.before_input(row)
                except AccountError as exc: raise VerbError(str(exc),str(exc),**exc.context) from None
            receipt = await self.store.get_send_receipt(sid, request, include_display_text=True, include_submission_identity=True)
            actor = self.comms._send_provenance(msg)[1]
            if (not receipt or receipt.get("optimistic_id") != optimistic
                    or not receipt.get("actor_trusted") or receipt.get("actor_stream_id") != actor):
                raise VerbError("queued_send_now_receipt_mismatch", "Selected provider-owned receipt required")
            key = self.operation_key(sid, generation, request)
            previous, _ = await self._record(key)
            if previous and previous["state"] != "queued":
                return self._reply(msg, previous, reason="operation_replay")
            if not previous:
                raise VerbError("queued_send_now_generation_unproven", "Selected queued generation is not confirmed")
            events = await self._events(sid)
            if self._intake(events, request):
                return self._reply(msg, reason="already_consumed")
            if not str(receipt.get("reason") or "").endswith("provider_queued"):
                raise VerbError("queued_send_now_pending", "Selected native intake is not confirmed")
            pane = await tmux.capture(name)
            composer_empty = claude_composer_empty(pane)
            if not composer_empty:
                rc, styled = await tmux.run("capture-pane", "-p", "-e", "-t", f"={name}:")
                composer_empty = rc == 0 and claude_queue_composer_empty(styled)
                pane = re.sub(r"\x1b\[[0-9;]*m", "", styled) if rc == 0 else ""
            if (not prompt_in_native_queue(pane, receipt.get("display_text") or "", row["provider"])
                    or not composer_empty):
                raise VerbError("queued_send_now_pending", "Native queue ownership or empty draft is not confirmed")
            source = await self.source_snapshot(row)
            if not source:
                raise VerbError("queued_send_now_source_unproven", "Native pane identity is not confirmed")
            # A native input can precede daemon ingestion while the pane still
            # paints old queue chrome. Digest candidates are not attribution:
            # any possible selected intake since admission refuses keys until
            # normal authoritative reconciliation resolves it.
            if possible_native_intake(receipt, source.get("input_candidates", [])):
                raise VerbError("queued_send_now_pending", "Native intake is ahead of reconciliation")
            operation = {"key": key, "stream_id": sid, "generation": generation,
                         "original_request_id": request, "optimistic_id": optimistic,
                         "receipt_id": receipt["receipt_id"], "route": route, "owner": self.owner,
                         "provider": row["provider"], "executable_sha256": row["account_binding"]["executable_sha256"],
                         "source_file_id": source.get("file_id"), "source_watermark": source.get("watermark"),
                         "native_executable_sha256": source.get("native_executable_sha256"),
                         "native_executable_file_id": source.get("native_executable_file_id"),
                         "watermark": max((e["daemon_seq"] for e in events), default=0),
                         "state": "dispatch_claimed", "created_at": time.time()}
            operation, claimed = await self._record(key, expected={"queued"}, update=operation)
            if not claimed:
                return self._reply(msg, operation, reason="operation_replay")
            current = await self.store.fetch_session(host, name) or {}
            if any(current.get(key) != row.get(key) for key in (
                    "status", "session_generation", "pane_pid", "observer_binding", "account_binding")):
                await self._record(key, expected={"dispatch_claimed"},
                                   update={"state": "cancelled", "reason": "binding_changed"})
                raise VerbError("stale_session_generation", "Selected source binding changed")

            async def dispatch():
                if chat:
                    try:
                        check_operator(self.comms, auth, chat)
                    except VerbError:
                        # No keys attempted. A fresh request must repeat every check.
                        await self._record(key, expected={"dispatch_claimed"}, update=previous)
                        raise
                return await tmux.run("send-keys", "-t", f"={name}:", "C-x", "C-s")

            try:
                if account_runtime is not None:
                    try:
                        async with account_runtime.input_guard(row,message={'_auth_context':auth,'request_id':request},claim=True):
                            result = await dispatch()
                    except AccountError as exc:
                        await self._record(key, expected={"dispatch_claimed"},update={"state":"cancelled","reason":str(exc)})
                        raise VerbError(str(exc),str(exc),phase="not_started",**exc.context) from None
                else:
                    result = await dispatch()
                if result and result[0] != 0:
                    raise VerbError("queued_send_now_key_uncertain", "Native control dispatch is unconfirmed")
            except VerbError as exc:
                if exc.extra.get("phase")=="not_started": raise
                await self._record(key, expected={"dispatch_claimed"}, update={"state":"indeterminate","reason":"key_dispatch_uncertain"})
                raise
            except BaseException:
                await self._record(key, expected={"dispatch_claimed"}, update={"state": "indeterminate", "reason": "key_dispatch_uncertain"})
                raise
            operation, _ = await self._record(key, expected={"dispatch_claimed"}, update={"state": "completed"})
            self.request_tick()
            return self._reply(msg, operation)

    async def cancel_locked(self, sid, generation):
        def operation(conn):
            with conn:
                if sid is None:
                    conn.execute("""
                        UPDATE kv SET v=json_set(v,'$.state','cancelled','$.reason','codex_send_now_retired')
                         WHERE k GLOB 'queued-send-now.operation.*' AND CASE WHEN json_valid(v) THEN
                           json_extract(v,'$.state') NOT IN ('completed','cancelled')
                           AND (json_extract(v,'$.route')='codex-continue' OR json_extract(v,'$.provider')='codex' OR EXISTS (
                               SELECT 1 FROM v2_session_generation_history g
                                WHERE g.host=substr(json_extract(v,'$.stream_id'),1,instr(json_extract(v,'$.stream_id'),':')-1)
                                  AND g.session_name=substr(json_extract(v,'$.stream_id'),instr(json_extract(v,'$.stream_id'),':')+1)
                                  AND g.generation=json_extract(v,'$.generation') AND g.provider='codex'
                           )) END
                    """)
                    return
                for row in conn.execute("SELECT k,v FROM kv WHERE k GLOB ?", (PREFIX + "*",)).fetchall():
                    value = json.loads(row[1])
                    if value["stream_id"] == sid and value["generation"] == generation and value["state"] not in {"completed", "cancelled"}:
                        value.update(state="cancelled", reason="explicit_stop")
                        conn.execute("UPDATE kv SET v=? WHERE k=?", (json.dumps(value), row[0]))
        await self.store.submit(operation)

    def request_tick(self):
        """Coalesce native-event notifications; never block the ingest pump."""
        if self.closed:
            return
        self.may_have_work = True
        self.commit_wake.wake()

    def start(self):
        if self.reconcile_task is not None:
            return

        async def observe_commits():
            while not self.closed:
                await self.commit_wake.wait(float("inf"))
                self.may_have_work = True
                try:
                    await self.tick()
                except Exception as exc:
                    log.warning("queued Send now reconcile failed: %s", type(exc).__name__)
        self.reconcile_task = asyncio.create_task(observe_commits())

    async def tick(self):
        async with self.tick_lock:
            if not self.closed:
                await self._tick()

    async def _tick(self):
        now = self.clock()
        if not self.may_have_work and now < self.next_scan_at:
            return

        if not self.next_scan_at:
            await self.cancel_locked(None, None)
            self.next_scan_at = now

        def pending(conn):
            return [json.loads(row[0]) for row in conn.execute(f"SELECT v FROM kv WHERE {QUEUED_SEND_NOW_RUNNABLE}")]

        # Consume the wake before yielding so writes and events during the scan survive.
        # The reader only finds candidates; each is re-read on the writer under the seat fences.
        self.may_have_work = False
        try:
            waiting = await self.store.read_feature(pending)
        except BaseException:
            self.may_have_work = True
            raise
        self.next_scan_at = now + IDLE_SCAN_INTERVAL_S
        for operation in waiting:
            if operation["state"] == "continue_retry_wait":
                self.next_scan_at = min(self.next_scan_at, operation["next_retry_at"])
            else:
                self.may_have_work = True
        start = self.scan_offset % len(waiting) if waiting else 0
        selected = (waiting[start:] + waiting[:start])[:8]
        self.scan_offset = start + len(selected)
        for operation in selected:
            if self.closed: return
            try:
                await self._reconcile_one(operation)
            except VerbError as exc:
                if exc.code != "thread_receiver_pending":
                    raise
                # Only this receiver is held. Keep its operation runnable.
                self.may_have_work = True

    async def _reconcile_one(self, operation):
        key, sid = operation["key"], operation["stream_id"]
        host, name = self.sessions.split(sid)
        async with self.sessions._lifecycle_lock(host, name), self.comms._pane_input_lock(sid):
            current, _ = await self._record(key)
            if not current or current["state"] in {"completed", "cancelled"}:
                return
            row = await self.store.fetch_session(host, name) or {}
            if row.get("status") != "open" or row.get("session_generation") != current["generation"]:
                await self._record(key, update={"state": "cancelled", "reason": "generation_closed_or_replaced"})
                return
            if current["state"] == "dispatch_claimed":
                if current["owner"] == self.owner: return
                current, _ = await self._record(key, update={"state": "indeterminate", "reason": "key_dispatch_crash"})
            if current["state"] == "indeterminate":
                if self._intake(await self._events(sid), current["original_request_id"]):
                    await self._record(key, expected={"indeterminate"}, update={"state": "completed", "reason": "native_intake_observed"})

    async def close(self):
        self.closed = True
        if self.reconcile_task is not None:
            self.reconcile_task.cancel()
            await asyncio.gather(self.reconcile_task, return_exceptions=True)
