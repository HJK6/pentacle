"""Supply current assistant guidelines to the bound seats, when enabled."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# Reuse the same resolver and front-matter parser as agent-orch spawn.
_AGENT_ORCH = str(Path(__file__).resolve().parents[1] / 'agent-orch')
if _AGENT_ORCH not in sys.path:
    sys.path.insert(0, _AGENT_ORCH)
from agent_orch.role_baseline import resolve_memory_repo_path, _strip_front_matter
from agent_orch.config import load_config

log = logging.getLogger('chat_streamd_v2.assistant_guidelines')
DEFAULT_FRONT_DESK = ('agents/assistant_baseline.md',)
DEFAULT_ADVISOR = ('agents/assistant_authority_baseline.md',)
DELIVERY_TOKEN = object()
RULES_RECORD = Path(__file__).resolve().parents[2] / ".pentacle-deploy/rules.json"


def _installed_rules(root: Path) -> dict[str, str]:
    """Use the updater's committed hashes and deliver the same bytes we checked."""
    record = json.loads(RULES_RECORD.read_bytes())
    if (not isinstance(record, dict) or not isinstance(record.get("hashes"), dict)
            or not re.fullmatch("[0-9a-f]{40}", str(record.get("commit", "")))):
        raise ValueError("missing rules record")
    expected = (*DEFAULT_FRONT_DESK, *DEFAULT_ADVISOR, "agents/assistant_conversation_baseline.md",
                "agents/planner_baseline.md")
    verified = {}
    for name in expected:
        path = root / name
        if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("invalid installed rule")
        data = path.read_bytes()
        public = (Path(__file__).resolve().parents[2] / "process" / name).read_bytes()
        # The installer appends the owner's private planner instructions only here.
        matches = data.startswith(public) if name == "agents/planner_baseline.md" else data == public
        if not public or not matches or hashlib.sha256(data).hexdigest() != record["hashes"].get(name):
            raise ValueError("installed rule differs from release")
        verified[name] = data.decode().replace("\r\n", "\n").replace("\r", "\n")
    return verified


def read_set(paths: tuple[str, ...], config: Any = None, *, installed=False) -> tuple[str, str] | None:
    try:
        config = config or (SimpleNamespace() if os.environ.get('AGENT_ORCH_MEMORY_REPO') is not None else load_config())
        root = resolve_memory_repo_path(config)
    except (OSError, ValueError) as exc:
        log.warning('guidelines memory repository configuration unavailable: %s', exc)
        return None
    if root is None:
        log.warning('guidelines memory repository unavailable')
        return None
    try:
        root = root.resolve()
        verified = _installed_rules(root) if installed else {}
    except (OSError, ValueError, RuntimeError):
        return None
    parts = []
    for item in paths:
        try:
            path = (root / item).resolve()
            if not path.is_relative_to(root) or Path(item).is_absolute():
                raise ValueError('path outside memory repository')
            content = verified[item] if item in verified else path.read_text(encoding='utf-8')
            parts.append(_strip_front_matter(content))
        except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
            log.warning('guidelines file %s unavailable: %s', item, exc)
            return None
    text = ''.join(parts)
    return hashlib.sha256(text.encode('utf-8')).hexdigest(), text


class AssistantGuidelines:
    def __init__(self, store: Any, composite: Any, rulings: Any, comms: Any, *, env=None):
        self.store, self.composite, self.rulings, self.comms = store, composite, rulings, comms
        env = os.environ if env is None else env
        self._automatic = 'PENTACLE_ASSISTANT_GUIDELINES_ENABLED' not in env
        self._explicit = str(env.get('PENTACLE_ASSISTANT_GUIDELINES_ENABLED', '')).lower() in {'1', 'true', 'yes', 'on'}
        self.paths = {
            'front_desk': tuple(filter(None, env.get('PENTACLE_ASSISTANT_GUIDELINES_FRONT_DESK_FILES', os.pathsep.join(DEFAULT_FRONT_DESK)).split(os.pathsep))),
            'advisor': tuple(filter(None, env.get('PENTACLE_ASSISTANT_GUIDELINES_ADVISOR_FILES', os.pathsep.join(DEFAULT_ADVISOR)).split(os.pathsep))),
        }
        self._fd_lock = asyncio.Lock()
        from assistant_brief import Brief
        self.brief = Brief(store, composite)

    @property
    def enabled(self):
        if not self._automatic:
            return self._explicit
        cfg = self.composite.config
        return (getattr(cfg, 'enabled', False) and getattr(cfg, 'direct_primary', False)
                and self.paths['front_desk'][:1] == DEFAULT_FRONT_DESK
                and self.paths['advisor'][:1] == DEFAULT_ADVISOR)

    def load(self, seat):
        # A short-lived advisor's launch brief is independent of delivery to bound seats.
        return read_set(self.paths[seat]) if self.paths[seat] else None

    def _delivery(self, seat):
        if self._automatic:
            return read_set(self.paths[seat], installed=True)
        return self.load(seat)

    async def _read_record(self, seat):
        raw = await self.store.get('assistant.guidelines.' + seat)
        try:
            value = json.loads(raw) if raw else {}
            return value if isinstance(value, dict) else {}
        except (ValueError, TypeError):
            return {}

    async def _write_record(self, seat, record):
        # The current record retains the pending tell ID and the previous
        # confirmed delivery. The tell ledger owns delivery history.
        await self.store.put('assistant.guidelines.' + seat, json.dumps(record, sort_keys=True))

    async def _record(self, seat, stream, generation, identity, *, tell_id, status):
        prior = await self._read_record(seat)
        previous = None
        if (prior.get('stream_id'), prior.get('generation')) == (stream, generation):
            if prior.get('delivery_status') == 'delivered':
                previous = {'identity': prior.get('identity'), 'delivered_at': prior.get('delivered_at')}
            else:
                previous = prior.get('previous_delivery')
        await self._write_record(seat, {
            'stream_id': stream, 'generation': generation, 'identity': identity,
            'delivered_at': time.time(), 'delivery_status': status, 'tell_id': tell_id,
            'pending': False, 'previous_delivery': previous,
        })

    async def _reconcile(self, seat, record):
        if record.get('delivery_status') not in {'committed_pending_proof', 'pasted_unsubmitted', 'proof_unavailable'}:
            return record
        get = getattr(self.store, 'get_tell_delivery', None)
        promote = getattr(self.store, 'promote_tell_delivery', None)
        if not callable(get) or not callable(promote):
            return record
        prior = await get(record.get('tell_id'))
        if prior is not None:
            prior = await promote(record['tell_id'], prior['payload_digest'], reconcile=True) or prior
            if (prior.get('reply') or {}).get('delivery_status') == 'delivered':
                record['delivery_status'] = 'delivered'
                await self._write_record(seat, record)
        return record

    async def inspect(self, stream):
        if not self.enabled:
            return None
        fd = await self.composite.binding()
        advisor = await self.rulings.binding()
        for role, binding in (('front_desk', fd), ('advisor', advisor)):
            if stream != binding.get('stream_id') or not binding.get('generation'):
                continue
            record = await self._read_record(role)
            if record.get('delivery_status') in {'committed_pending_proof', 'pasted_unsubmitted', 'proof_unavailable'}:
                get = getattr(self.store, 'get_tell_delivery', None)
                receipt = await get(record.get('tell_id')) if callable(get) else None
                if receipt and (receipt.get('reply') or {}).get('delivery_status') == 'delivered':
                    record = {**record, 'delivery_status': 'delivered'}
            current = self._delivery(role)
            matching_seat = (record.get('stream_id'), record.get('generation')) == (stream, binding['generation'])
            delivered = (record if record.get('delivery_status') == 'delivered'
                         else record.get('previous_delivery') or {}) if matching_seat else {}
            return {'seat': role, 'identity': delivered.get('identity'),
                    'delivered_at': delivered.get('delivered_at'),
                    'delivery_status': record.get('delivery_status') if matching_seat else None,
                    'matches_current': bool(current and delivered.get('identity') == current[0])}
        return None

    async def is_current(self, seat, stream, generation):
        binding = await (self.composite.binding() if seat == 'front_desk' else self.rulings.binding())
        if seat == 'advisor' and binding.get('state') != 'ready':
            return False
        return (binding.get('stream_id'), binding.get('generation')) == (stream, generation)

    async def front_desk(self, *, stream=None, generation=None, previous=None, current=None, on_incomplete=None):
        if not self.enabled:
            return
        async with self._fd_lock:
            binding = await self.composite.binding()
            target, gen = binding.get('stream_id'), binding.get('generation')
            if not target or not gen:
                if stream is None:
                    await self.store.enqueue_composite_tell(name=self.composite.config.name,
                        tell_id='guidelines:pending:' + self.composite.config.name,
                        from_stream_id='daemon:guidelines', body='guidelines:refresh', request_id='')
                return False
            if stream is not None and (stream, generation) != (target, gen):
                return False
            record = await self._reconcile('front_desk', await self._read_record('front_desk'))
            same = (record.get('stream_id'), record.get('generation')) == (target, gen)
            compacted = previous is not None and current is not None and current * 2 < previous
            unconfirmed = record.get('delivery_status') in {'committed_pending_proof', 'pasted_unsubmitted', 'proof_unavailable'}
            rate_limited = same and time.time() - float(record.get('delivered_at') or 0) < 600
            if unconfirmed and rate_limited:
                if compacted:
                    record['pending'] = True
                    record['pending_reason'] = 'compaction'
                    await self._write_record('front_desk', record)
                return False
            loaded = self._delivery('front_desk')
            if loaded is None:
                if same:
                    record['pending'] = True
                    await self._write_record('front_desk', record)
                return False
            identity, text = loaded
            needed = not same or record.get('identity') != identity or compacted or record.get('pending')
            if not needed:
                return not unconfirmed
            if rate_limited:
                if compacted:
                    record['pending_reason'] = 'compaction'
                if not record.get('pending') or compacted:
                    record['pending'] = True
                    await self._write_record('front_desk', record)
                return
            from front_desk_digest import WAKE_TOKEN
            tell_id = 'guidelines:' + uuid.uuid4().hex
            try:
                reason = 'compaction' if compacted else ('rebind' if record and not same else 'bind' if not same else record.get('pending_reason', 'requested'))
                brief = getattr(self, 'brief', None)
                if brief is None:
                    from assistant_brief import Brief
                    brief = Brief(self.store, self.composite)
                if not same and target == record.get('stream_id'):
                    reason = 'restore'
                brief_text = await brief.text(reason, binding=binding)
                reply = await self.comms.tell({'to_stream_id': target, 'from_stream_id': 'daemon:guidelines',
                    'text': f'[role baseline: assistant]\nguidelines {identity[:12]}\n{text}\n\n{brief_text}',
                    'tell_id': tell_id, 'sanitize': True,
                    '_front_desk_wake_token': WAKE_TOKEN, '_guidelines_token': DELIVERY_TOKEN,
                    '_guidelines_role': 'front_desk', '_guidelines_generation': gen})
                if reply.get('delivery_status') in {'delivered', 'committed_pending_proof', 'pasted_unsubmitted', 'proof_unavailable'}:
                    await self._record('front_desk', target, gen, identity, tell_id=tell_id,
                                       status=reply['delivery_status'])
                    return reply['delivery_status'] == 'delivered'
            except Exception:
                if on_incomplete is not None:
                    on_incomplete('guideline_delivery')
                log.exception('front desk guidelines delivery failed target=%s', target)

    async def advisor_for_target(self, target):
        if not self.enabled:
            return None
        if await self.store.submit(lambda c: c.execute(
                "SELECT 1 FROM v2_advisor_sessions WHERE stream_id=? AND ended_at IS NULL", (target,)).fetchone()):
            return None
        binding = await self.rulings.binding()
        if binding.get('state') != 'ready' or target != binding.get('stream_id') or not binding.get('generation'):
            return None
        loaded = self._delivery('advisor')
        if loaded is None:
            return None
        record = await self._reconcile('advisor', await self._read_record('advisor'))
        # A committed baseline was submitted, and its stamped input is SYSTEM, so
        # retained proof may never confirm it. Input that may still be unsubmitted
        # holds advisor tells for ten minutes, never until the generation changes.
        if ((record.get('stream_id'), record.get('generation')) == (target, binding['generation'])
                and record.get('delivery_status') in {'pasted_unsubmitted', 'proof_unavailable'}
                and time.time() - float(record.get('delivered_at') or 0) < 600):
            from sessions import VerbError
            raise VerbError('guidelines_delivery_unconfirmed', 'previous advisor guidelines delivery is unconfirmed')
        identity, text = loaded
        return binding['generation'], identity, f'[role baseline: assistant_authority]\nguidelines {identity[:12]}\n{text}'

    async def advisor_record(self, target, generation, identity, tell_id, status):
        await self._record('advisor', target, generation, identity, tell_id=tell_id, status=status)
