"""Bounded, forward-only reads from Claude child files of a bound parent.

Offsets and pending spans are deliberately process-local: an interrupted span is
unknown after restart, never a reason to replay historical transcript contents.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
from dataclasses import dataclass
from typing import Any

from usage_admission import epoch

MAX_FILES = 64
MAX_BYTES = 64 * 1024
MAX_RECORDS = 256
# Two milliseconds for provider and local timestamp truncation.
ACTIVATION_UNCERTAINTY_S = 0.002
_NAME = re.compile(r'agent-([A-Za-z0-9_-]+)\.jsonl\Z')


def sanitize_record(record: dict[str, Any]) -> dict[str, Any] | None:
    """Emit only the identity, time, model and validated native usage fields."""
    message = record.get('message')
    usage = message.get('usage') if isinstance(message, dict) else None
    key = message.get('id') if isinstance(message, dict) else None
    fields = ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens')
    if (not isinstance(key, str) or not key.strip() or len(key) > 256 or not isinstance(usage, dict)
            or any(type(usage.get(field)) is not int or usage[field] < 0 for field in fields)):
        return None
    model = message.get('model')
    if not isinstance(model, str) or not model.strip() or len(model) > 128:
        model = None
    return {'type': 'assistant', 'sessionId': record['sessionId'], 'isSidechain': True,
            'agentId': record['agentId'], 'transcript_ts': record.get('timestamp'),
            'message': {'id': key, 'usage': {field: usage[field] for field in fields}, 'model': model}}


@dataclass
class Cursor:
    identity: tuple[int, int]
    offset: int
    discard_prefix: bool = False


class ChildReader:
    def __init__(self, *, clock=time.time):
        self.clock = clock
        self.parents: dict[tuple[str, str], dict[str, Any]] = {}

    def _directory(self, parent: str, native: str) -> int | None:
        if os.path.basename(parent) != native + '.jsonl':
            raise ValueError('parent_native_mismatch')
        flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
        base = os.open(os.path.dirname(parent), flags)
        try:
            try:
                parent_dir = os.open(native, flags, dir_fd=base)
            except FileNotFoundError:
                return None
            try:
                try:
                    return os.open('subagents', flags, dir_fd=parent_dir)
                except FileNotFoundError:
                    return None
            finally:
                os.close(parent_dir)
        finally:
            os.close(base)

    def poll(self, parent: str, native: str, generation: str, *, not_before: float) -> dict[str, Any]:
        """Return spans; call acknowledge only after the receiving store commits.

        First visit establishes existing file offsets before activation. No file
        seen in that baseline is read from the beginning. Invalid files and
        source changes set ``gap``; they never become zero usage.
        """
        key = (parent, generation)
        state = self.parents.get(key)
        first = state is None
        if first:
            state = {'activation': None, 'files': {}}
        directory = self._directory(parent, native)
        if directory is None:
            if first:
                state['activation'] = max(not_before, self.clock())
                self.parents[key] = state
            return {'activation': state['activation'], 'spans': [], 'gap': False}
        spans = []
        gap = False
        overflow = False
        read_budget = MAX_BYTES
        try:
            with os.scandir(directory) as entries:
                files = []
                for entry in entries:
                    if len(files) >= MAX_FILES:
                        gap = True
                        overflow = True
                        break
                    files.append(entry.name)
            for name in sorted(files):
                if not first and read_budget <= 0:
                    break
                match = _NAME.fullmatch(name)
                if not match:
                    gap = True
                    continue
                try:
                    fd = os.open(name, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0), dir_fd=directory)
                    try:
                        st = os.fstat(fd)
                        if not stat.S_ISREG(st.st_mode):
                            gap = True
                            continue
                        ident = (st.st_dev, st.st_ino)
                        cursor = state['files'].get(name)
                        if first:
                            partial = st.st_size > 0 and os.pread(fd, 1, st.st_size - 1) != b'\n'
                            state['files'][name] = Cursor(ident, st.st_size, partial)
                            continue
                        if cursor is None:
                            cursor = state['files'][name] = Cursor(ident, 0)
                        if cursor.identity != ident or st.st_size < cursor.offset:
                            gap = True
                            partial = st.st_size > 0 and os.pread(fd, 1, st.st_size - 1) != b'\n'
                            state['files'][name] = Cursor(ident, st.st_size, partial)
                            continue
                        if st.st_size == cursor.offset:
                            continue
                        os.lseek(fd, cursor.offset, os.SEEK_SET)
                        chunk = os.read(fd, read_budget)
                        read_budget -= len(chunk)
                        last = chunk.rfind(b'\n')
                        if last < 0:
                            if len(chunk) >= MAX_BYTES:
                                gap = True
                                digest = hashlib.sha256(f'{os.path.abspath(parent)}\0{name}\0{ident[0]}\0{ident[1]}'.encode()).hexdigest()
                                spans.append({'name': name, 'identity': ident, 'end': cursor.offset + len(chunk),
                                              'records': [], 'digest': digest, 'agent_id': match.group(1),
                                              'discard_prefix_after': True})
                            continue
                        consumed = chunk[:last + 1]
                        if cursor.discard_prefix:
                            first_line = consumed.find(b'\n') + 1
                            consumed = consumed[first_line:]
                        records = []
                        pos = cursor.offset + (last + 1 - len(consumed))
                        end = pos
                        for line in consumed.splitlines(keepends=True):
                            if len(records) >= MAX_RECORDS:
                                break
                            end += len(line)
                            try:
                                record = json.loads(line)
                            except (ValueError, UnicodeDecodeError):
                                gap = True
                                continue
                            if not isinstance(record, dict) or record.get('type') != 'assistant':
                                continue
                            if (record.get('isSidechain') is not True or record.get('sessionId') != native
                                    or record.get('agentId') != match.group(1)):
                                gap = True
                                continue
                            stamp = epoch(record.get('timestamp'))
                            if stamp is None or stamp <= state['activation'] + ACTIVATION_UNCERTAINTY_S:
                                gap = True
                                continue
                            message = record.get('message')
                            if not isinstance(message, dict) or 'usage' not in message:
                                continue
                            records.append(record)
                        digest = hashlib.sha256(f'{os.path.abspath(parent)}\0{name}\0{ident[0]}\0{ident[1]}'.encode()).hexdigest()
                        spans.append({'name': name, 'identity': ident, 'end': end, 'records': records,
                                      'digest': digest, 'agent_id': match.group(1)})
                    finally:
                        os.close(fd)
                except OSError:
                    gap = True
            if first:
                if overflow:
                    return {'activation': None, 'spans': [], 'gap': True}
                state['activation'] = max(not_before, self.clock())
                self.parents[key] = state
        finally:
            os.close(directory)
        return {'activation': state['activation'], 'spans': spans, 'gap': gap}

    def acknowledge(self, parent: str, generation: str, span: dict[str, Any]) -> None:
        state = self.parents.get((parent, generation))
        cursor = state['files'].get(span['name']) if state else None
        if cursor is not None and cursor.identity == span['identity'] and span['end'] >= cursor.offset:
            cursor.offset = span['end']
            cursor.discard_prefix = bool(span.get('discard_prefix_after'))

    def forget(self, parent: str, generation: str) -> None:
        self.parents.pop((parent, generation), None)


class ChildCoverageFile:
    """Private forward-capture marker; never stores transcript records or cursors."""
    def __init__(self, path: str = '~/.local/state/pentacle-satellite/child_usage.json'):
        self.path = os.path.expanduser(path)

    def write(self, *, activated_at: str | None, status: str) -> None:
        if status not in ('active_unknown', 'unknown') or (activated_at is not None and (
                not isinstance(activated_at, str) or len(activated_at) > 64 or epoch(activated_at) is None)):
            raise ValueError('invalid child coverage')
        directory = os.path.dirname(self.path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        data = json.dumps({'version': 1, 'activated_at': activated_at, 'status': status},
                          separators=(',', ':')).encode()
        fd, temporary = tempfile.mkstemp(prefix='.child-usage-', dir=directory)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError('child coverage short write')
                view = view[written:]
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            os.unlink(temporary)
            raise
        else:
            os.close(fd)
        try:
            os.replace(temporary, self.path)
        except BaseException:
            os.unlink(temporary)
            raise
        directory_fd = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
