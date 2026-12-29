#!/usr/bin/env python3
"""Pentacle's plain TTY REPL over Cursor print mode; stdlib only.

No provider bytes are interpreted as terminal controls or admission receipts.
The only source of a receipt is admission from the pane input descriptor.
"""
from __future__ import annotations

import argparse
from collections import deque
import codecs
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import termios
import time
import tty
import unicodedata

from cursor_receipts import receipt_key


REFUSAL_CLASS = b'ActionRequiredError'
FAILED_SUBTYPES = ('error', 'error_during_execution', 'error_max_turns')


def _failed_result(record: dict) -> dict:
    """Structural fields of a failed result; Cursor's own text never reaches the transcript."""
    subtype = record.get('subtype')
    kept = {'type': 'result', 'subtype': subtype if subtype in FAILED_SUBTYPES else 'error', 'is_error': True}
    for key in ('duration_ms', 'duration_api_ms'):
        if type(record.get(key)) in (int, float):
            kept[key] = record[key]
    usage = record.get('usage')
    if isinstance(usage, dict):
        numbers = {k: v for k, v in usage.items() if isinstance(k, str) and k.isidentifier() and type(v) is int}
        if numbers:
            kept['usage'] = numbers
    return kept


def _safe(text: str) -> str:
    return ''.join(c for c in text if c in '\n\t' or c.isprintable()).replace('\x1b', '')


def _size():
    try:
        return os.get_terminal_size(1)
    except OSError:
        return os.terminal_size((80, 24))


def _rows(text: str) -> int:
    """How many rows below its first one the terminal gives this text."""
    columns, rows, column = _size().columns, 0, 0
    for char in text:
        width = 0 if unicodedata.category(char) in ('Mn', 'Me') else 2 if unicodedata.east_asian_width(char) in 'WF' else 1
        if char == '\n' or column + width > columns:
            rows, column = rows + 1, 0
        if char != '\n':
            column += width
    return rows


class Repl:
    def __init__(self, args):
        self.args = args
        self.queue = deque()
        self.n = 0
        self.child = None
        self.current = 0
        self.started = 0.0
        self.shown = ''  # the unterminated line: the prompt or the working line, with its draft
        self.second = 0
        self.stdout = b''
        self.stderr_class = 'other'
        self.stderr_tail = b''
        self.result_seen = False
        self.result_error = False
        self.failed_identity = False
        self.stopping = False
        self.draft = ''
        self.paste = False
        self.escape = ''
        self.fd = None

    def record(self, record: dict, *, stamp=True) -> None:
        if stamp:
            at = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
            record = {**record, 'pentacle_at': at}
        data = (json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
        if os.write(self.fd, data) != len(data):
            raise OSError('short transcript write')
        os.fsync(self.fd)

    def said(self, *messages: str) -> None:
        """Record admitted messages. Cursor's echo can be missing, late, empty or another text, so it is never stored."""
        for message in messages:
            self.record({'type':'user', 'message':{'role':'user', 'content':[{'type':'text', 'text':message}]}})

    def end(self, event: str, **fields) -> None:
        # Messages still queued get no turn any more.
        self.said(*(message for _, message in self.queue if event in ('identity_mismatch', 'exit')))
        self.record({'type':'pentacle_repl', 'event':event, **fields})

    def clear(self) -> str:
        rows, self.shown = _rows(self.shown), ''
        return '\r\x1b[2K' + '\x1b[A\x1b[2K' * rows

    def line(self, text: str) -> None:
        print(self.clear() + text, flush=True)

    def prompt(self):
        text = '› ' + _safe(self.draft).replace('\n', '\n  ').expandtabs()
        if self.child:
            self.second = int(time.monotonic() - self.started)
            text = f'Working ({self.second}s)' + (f' {text}' if self.draft else '')
        print(self.clear() + text, end='', flush=True)
        self.shown = text

    def admit(self):
        message, self.draft = self.draft.strip(), ''
        if not message:
            self.prompt()
            return
        if message == '/exit':
            self.stopping = True
            return
        if self.failed_identity:
            self.line('! identity mismatch')
            return
        self.n += 1
        self.line(f'» #{self.n} {receipt_key(message)}')
        self.queue.append((self.n, message))

    def start(self):
        if self.child or not self.queue or self.stopping or self.failed_identity:
            return
        self.current, message = self.queue.popleft()
        self.line(f'▶ #{self.current}')
        self.said(message)
        args = self.args
        if self.current == 1 and getattr(args, 'setup', ''):
            # Cursor takes no separate instructions. The chat keeps the message as it was sent.
            message = args.setup + '\n\n' + message
        command = [args.agent, '-p', '--trust', '--force', '--disable-auto-update',
                   '--workspace', args.cwd, '--resume=' + args.chat_id,
                   '--output-format', 'stream-json', '--stream-partial-output',
                   '--model', args.model, '--', message]
        self.stdout = b''
        self.stderr_class = 'other'
        self.stderr_tail = b''
        self.result_seen = False
        self.result_error = False
        self.started = time.monotonic()
        try:
            self.child = subprocess.Popen(command, cwd=args.cwd, stdin=subprocess.DEVNULL,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                          start_new_session=True)
            os.set_blocking(self.child.stdout.fileno(), False)
            os.set_blocking(self.child.stderr.fileno(), False)
        except OSError:
            self.end('turn_failed', n=self.current, exit=127, stderr_class='other')
            self.line(f'! #{self.current} other')
            self.prompt()

    def stop_child(self):
        child = self.child
        if child is None:
            return
        # Reap the leader before the final group signal. macOS may report
        # EPERM for a just-exited zombie leader until waitpid consumes it.
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            child.wait(timeout=.1)
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
        child.stdout.close()
        child.stderr.close()
        self.child = None

    def interrupt(self):
        if not self.child:
            self.line('use /exit to close')
            self.prompt()
            return
        self.stop_child()
        self.end('interrupted', n=self.current)
        self.line(f'! #{self.current} interrupted')
        if not self.queue:
            self.prompt()

    def classify(self, data: bytes):
        # The class name may arrive split across reads; stderr is never stored.
        window = self.stderr_tail + data
        if REFUSAL_CLASS in window:
            self.stderr_class = 'ActionRequiredError'
        self.stderr_tail = window[-len(REFUSAL_CLASS):]

    def output(self, data: bytes):
        self.stdout += data or b''
        while b'\n' in self.stdout:
            raw, self.stdout = self.stdout.split(b'\n', 1)
            try:
                record = json.loads(raw)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(record, dict):
                continue
            if record.get('type') == 'system' and record.get('subtype') == 'init' and record.get('session_id') != self.args.chat_id:
                self.end('identity_mismatch')
                self.failed_identity = True
                self.queue.clear()
                self.stop_child()
                self.line('! identity mismatch')
                return
            failed = record.get('type') == 'result' and (bool(record.get('is_error')) or record.get('subtype') != 'success')
            if failed:
                record = _failed_result(record)
            kind = record.get('type')
            if kind == 'user':
                continue
            self.record(record)
            if kind == 'result':
                self.result_seen = True
                self.result_error = self.result_error or failed
            if kind == 'assistant':
                content = record.get('message', {}).get('content', [])
                text = ''.join(part.get('text', '') for part in content if isinstance(part, dict) and part.get('type') == 'text') if isinstance(content, list) else ''
                if text:
                    # Deltas stay live on the pane; every display line is framed.
                    for line in _safe(text).splitlines():
                        self.line('│ ' + line)
            elif kind == 'tool_call':
                self.line('│ tool ' + str(record.get('subtype', '')))

    def input(self, text: str):
        render_draft = False
        for char in text:
            if char < ' ':
                # No paste mark holds a control key, so one ends a half-read mark: an urgent
                # message sends Escape right before its paste, whose own Escape starts the mark.
                self.escape = ''
            if self.escape or char == '\x1b':
                self.escape += char
                if self.escape in ('\x1b[200~', '\x1b[201~'):
                    self.paste = self.escape == '\x1b[200~'
                    self.escape = ''
                elif not any(seq.startswith(self.escape) for seq in ('\x1b[200~', '\x1b[201~')):
                    self.escape = ''
                continue
            if char == '\x03' and not self.paste:
                self.draft = ''
                self.interrupt()
                render_draft = False
            elif char == '\x04' and not self.paste:
                self.stopping = True
            elif char in '\r\n' and not self.paste:
                self.admit()
                render_draft = False
            elif char in ('\x7f', '\b') and not self.paste:
                self.draft = self.draft[:-1]
                render_draft = True
            elif char.isprintable() or (self.paste and char in '\r\n\t'):
                self.draft += '\n' if char == '\r' else char
                # Prefix draft continuation lines so input cannot forge receipts.
                render_draft = True

        if render_draft:
            self.prompt()

    def run(self):
        path = Path(self.args.transcript)
        expected = Path(self.args.cwd) / '.cursor/sessions' / (self.args.session_id + '.jsonl')
        if path != expected or path != path.resolve():
            raise ValueError('cursor_transcript_invalid')
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.fchmod(self.fd, 0o600)
        self.record({'type':'pentacle_repl', 'version':1, 'session_id':self.args.session_id,
                     'chat_id':self.args.chat_id, 'cwd':self.args.cwd, 'model':self.args.model,
                     'cli_version':self.args.cli_version}, stamp=False)
        self.record({'type':'pentacle_repl', 'event':'plan', 'plan':self.args.plan})
        old = termios.tcgetattr(0) if os.isatty(0) else None
        prior_signals = {}
        for sig in (signal.SIGTERM, signal.SIGHUP):
            prior_signals[sig] = signal.signal(sig, lambda *_: setattr(self, 'stopping', True))
        decoder = codecs.getincrementaldecoder('utf-8')('replace')
        try:
            if old:
                tty.setraw(0)
                # Keep output newline translation so captures have ordinary lines.
                state = termios.tcgetattr(0)
                state[1] = old[1]
                termios.tcsetattr(0, termios.TCSANOW, state)
            print('\x1b[?2004h', end='', flush=True)
            self.prompt()
            while not self.stopping:
                self.start()
                if self.child and (not self.shown or int(time.monotonic() - self.started) != self.second
                                   and _rows(self.shown) < _size().lines):
                    self.prompt()
                child = self.child
                readers = [0] + ([child.stdout, child.stderr] if child else [])
                ready, _, _ = select.select(readers, [], [], .05)
                if 0 in ready:
                    data = os.read(0, 65536)
                    if not data:
                        self.stopping = True
                    else:
                        self.input(decoder.decode(data))
                if child and self.child is child:
                    for pipe in (child.stdout, child.stderr):
                        if self.child is not child:
                            break
                        if pipe in ready:
                            data = os.read(pipe.fileno(), 65536)
                            if pipe is child.stdout:
                                self.output(data)
                            else:
                                self.classify(data)
                    if self.child and child.poll() is not None:
                        # Drain both pipes after exit, before closing the turn. The last line may lack its line end.
                        self.output((child.stdout.read() or b'') + b'\n')
                        if self.child is not child:
                            continue
                        self.classify(child.stderr.read() or b'')
                        if self.child is None:
                            continue
                        # One failure record per turn, also when an error result was seen.
                        if self.result_error or not self.result_seen:
                            self.end('turn_failed', n=self.current, exit=child.returncode, stderr_class=self.stderr_class)
                            self.line(f'! #{self.current} {self.stderr_class}')
                        else:
                            self.line(f'─ #{self.current} done {int((time.monotonic()-self.started)*1000)} ms')
                        # Kill any surviving per-turn descendants even on success.
                        self.stop_child()
                        if not self.queue:
                            self.prompt()
                    elif self.child and time.monotonic() - self.started > 1200:
                        self.interrupt()
        finally:
            self.stop_child()
            self.end('exit')
            os.close(self.fd)
            print('\x1b[?2004l', end='', flush=True)
            if old:
                termios.tcsetattr(0, termios.TCSANOW, old)
            for sig, handler in prior_signals.items():
                signal.signal(sig, handler)
        return 0


def main():
    parser = argparse.ArgumentParser()
    for name in ('agent', 'session-id', 'chat-id', 'transcript', 'cwd', 'model', 'cli-version'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--plan', default='unknown')
    parser.add_argument('--setup', default='', help='instructions placed before the first message')
    return Repl(parser.parse_args()).run()


if __name__ == '__main__':
    raise SystemExit(main())
