#!/usr/bin/env python3
"""Seed a hermetic chat-stream-v2 sessions DB for the web-mode E2E gate.

Run this with the daemon STOPPED, against the same `--db` path the daemon will
open. At boot the daemon rebuilds its inventory purely from this DB
(`main.py` → `sessions.refresh()`), so a seeded `open` session appears in the
sidebar and its seeded transcript loads over `requestStreamEvents` — with no
live provider, tmux pane, or network. This is what makes the gate deterministic.

Usage:
    python3 seed_web_gate.py --db <sessions.db> [--host local] \
        [--session web-gate-1] [--objective "web gate fixture"]

Prints one JSON line: {"stream_id": "...", "events": N}.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
import hashlib
import os
from pathlib import Path
import sys
import struct
import zlib

# Import the daemon's own store/ingest so the seed goes through the exact code
# paths the daemon reads back (session_created_at linkage, event identity).
_SERVICE_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "services", "chat-stream-v2"
)
_SERVICE_DIR = os.path.abspath(_SERVICE_DIR)
sys.path.insert(0, _SERVICE_DIR)
sys.path.insert(0, os.path.dirname(_SERVICE_DIR))

from module_paths import install as install_module_paths
install_module_paths()

from store import Store  # noqa: E402
from ingest import _identity_key  # noqa: E402
import recurrence  # noqa: E402

# A fixed, human-readable transcript so assertions can match exact strings.
TRANSCRIPT = [
    ("USER", "hello from the web gate fixture"),
    ("ASSIST_TEXT", "fixture assistant reply for the web gate"),
]

# Latest message of the second-host fixture: its sidebar preview must read as
# plain text (sidebar-preview-plain-text scenario) while the chat keeps Markdown.
MARKDOWN_PREVIEW = [
    ("ASSIST_TEXT", "## Result\n- **Gate** passed with *italics*, `inline code` and a [link](https://example.com/docs)"),
]

# Synthetic input, never a producer response. Both seeding and the live fixture
# driver use the candidate's Store/ingest and summary projection unchanged.
SEAM_STREAM = 'local:web-gate-seam'
SEAM_TEXT = ('## Summary fallback probe\n\nA paragraph before the list.\n\n'
             '- First item\n- Second item\n\n```ts\nconst first = 1;\n'
             '  const second = 2;\n```\n\nA final paragraph.')
SEAM_UPDATE = '## Later answer\n\n- Third item\n- Fourth item'
WRAP_FIXTURE = json.loads((Path(__file__).parent.parent / 'fixtures/wrap-paste.json').read_text())


SCHEDULE_FIXTURE = {
    "recurring_id": "5ced0000-0000-4000-8000-000000000001",
    "name": "Gate nightly retro",
    "oneshot_id": "sched-web-gate-oneshot",
    "oneshot_prompt": "web gate one-shot reminder",
}
_SPEC = "spec_gate__scheduled_section"
_PROVENANCE = json.dumps([{"spec_id": _SPEC, "provenance": "spawn_explicit",
                           "granting_principal": "operator", "granted_at": "2026-10-20T00:00:00Z"}])


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


async def seed_schedules(store: Store) -> None:
    """One active weekly rule and one pending one-shot, both days from firing.

    The weekly day is today + 3 in the rule's zone, so the scenario's pause,
    resume and time edit can never put an occurrence inside the run.
    """
    now = datetime.now(timezone.utc)
    zone = recurrence.zone("America/Chicago")
    day = recurrence.DAYS[(now.astimezone(zone).weekday() + 3) % 7]
    rule = {"every": "weekly", "at_time": "02:00", "days": [day], "tz": "America/Chicago"}
    timestamp = _iso(now)
    prompt = b"web gate seeded rule"
    template = dict(
        target_host="local", requested_provider="claude", requested_model="", requested_effort="",
        resolved_provider="claude", resolved_model="claude-sonnet-5-5", resolved_effort="high",
        prompt_sha256=hashlib.sha256(prompt).hexdigest(), prompt_b64=base64.b64encode(prompt).decode(),
        owner_spec_ids_json=json.dumps([_SPEC]), owner_spec_provenance_json=_PROVENANCE,
        objective="web gate fixture", objective_source="explicit", created_at=timestamp, updated_at=timestamp,
    )

    def write(conn) -> None:
        rule_row = dict(
            recurring_id=SCHEDULE_FIXTURE["recurring_id"], name=SCHEDULE_FIXTURE["name"], state="active",
            recurrence_json=json.dumps(rule), next_fire_at_utc=_iso(recurrence.next_occurrence(rule, now)),
            parent_mode="none", generation=1, **template,
        )
        conn.execute(
            f"INSERT INTO v2_recurring_schedules ({','.join(rule_row)}) VALUES ({','.join('?' for _ in rule_row)})",
            tuple(rule_row.values()),
        )
        shot = dict(
            schedule_id=SCHEDULE_FIXTURE["oneshot_id"], request_id="5ced0000-0000-4000-8000-0000000000a1",
            owner_service_actor="recurring", fires_at_utc=_iso(now + timedelta(days=30)),
            state="pending", generation=1, **template,
        )
        shot["prompt_b64"] = base64.b64encode(SCHEDULE_FIXTURE["oneshot_prompt"].encode()).decode()
        shot["prompt_sha256"] = hashlib.sha256(SCHEDULE_FIXTURE["oneshot_prompt"].encode()).hexdigest()
        conn.execute(
            f"INSERT INTO v2_schedules ({','.join(shot)}) VALUES ({','.join('?' for _ in shot)})",
            tuple(shot.values()),
        )
        conn.commit()

    await store.submit(write)


def _event(stream_id: str, kind: str, text: str, index: int) -> dict:
    return {
        "stream_id": stream_id,
        "provider": "claude",
        "kind": kind,
        "text": text,
        "timestamp": "2026-08-05T00:00:00Z",
        "raw": {"jsonl_record_uuid": f"web-gate-seed-{index}", "jsonl_event_index": index,
                **({'transport': 'claude-jsonl', 'source': 'structured'} if stream_id in (SEAM_STREAM, WRAP_FIXTURE['streamId']) else {})},
    }


async def seed(db: str, host: str, session: str, objective: str, token_file: str | None = None, blob_root: str | None = None) -> dict:
    store = Store(db)
    store.start()
    try:
        stream_id = f"{host}:{session}"
        # A top-level session with visibility="default": that is the exact value
        # the renderer's sidebar admits (renderer/sidebar_filter.js
        # filterSidebarSessions "fail closed on visibility" -> only 'default'),
        # and it is delivered to a loopback client's inventory. No parent =>
        # not a subagent, so it is not filtered out.
        # provider is required: the renderer's transcript selector reads
        # session.provider.toUpperCase() (pentacle-chat-core
        # selectSessionDetailFromStreamEvents), so a null provider throws.
        await store.open_session(
            host, session, visibility="default", role="worker",
            provider="claude", objective=objective,
        )
        if token_file:
            with open(token_file) as source:
                token = source.read().strip()
            assert await store.grant_stream_token(host, session, hashlib.sha256(token.encode()).hexdigest(), "sha256:v1") == "ok"
            if host == 'local' and session == 'web-gate-1':
                # A separate hidden, bound producer lets voice answers exercise
                # real composite admission without changing ordinary fixtures.
                producer = await store.open_session(
                    host, 'web-gate-voice-producer', visibility='hidden',
                    role='assistant', provider='claude', pane_status='pane_alive',
                    objective='Synthetic voice-answer question producer',
                )
                # One stream per token hash: derive a distinct producer
                # credential from the scratch token instead of sharing it.
                producer_token = hashlib.sha256(f'voice-producer:{token}'.encode()).hexdigest()
                assert await store.grant_stream_token(
                    host, 'web-gate-voice-producer', hashlib.sha256(producer_token.encode()).hexdigest(),
                    'sha256:v1',
                ) == 'ok'
                # Identity only. The producer credential is derived from the scratch
                # token the gate already tracks/removes. Never put it in a page.
                manifest = {'stream_id': 'local:web-gate-assistant',
                            'producer_stream_id': 'local:web-gate-voice-producer',
                            'producer_generation': producer['session_generation']}
                Path(db).parent.joinpath('voice-answers-fixture.json').write_text(json.dumps(manifest))
        appended = 0
        transcript = [] if session == 'web-gate-empty' else TRANSCRIPT + (MARKDOWN_PREVIEW if session == 'web-gate-second-host' else [])
        if stream_id == SEAM_STREAM:
            transcript = [('ASSIST_TEXT', SEAM_TEXT), ('TOOL_RESULT', 'Synthetic tool completed')]
            Path(db).parent.joinpath('client-seam-fixture.json').write_text(json.dumps({
                'stream_id': stream_id, 'text': SEAM_TEXT, 'update': SEAM_UPDATE,
            }))
        if stream_id == WRAP_FIXTURE['streamId']:
            transcript = [('ASSIST_TEXT', WRAP_FIXTURE['text'])]
        for index, (kind, text) in enumerate(transcript):
            event = _event(stream_id, kind, text, index)
            if index >= len(TRANSCRIPT) or stream_id in (SEAM_STREAM, WRAP_FIXTURE['streamId']):
                # The summary only takes messages from this session's lifecycle.
                event["timestamp"] = _iso(datetime.now(timezone.utc) + timedelta(milliseconds=index))
            result = await store.append_session_event(
                stream_id, event, identity=_identity_key(event), limit=500,
            )
            if result:
                appended += 1
        if session == 'web-gate-1':
            # Exercise the real producer and authenticated ingest, rather than
            # manufacturing a registry tag that could mask a parsing failure.
            from notify import _answer_back_text
            from message_envelopes import build_message_envelope
            from ingest import append_ingested_event
            wire = build_message_envelope('notification_answer',
                notice_id='notification-answer-multiline-web-fixture',
                body=_answer_back_text({'notification_id': 'notification-multiline-web-fixture',
                    'custom_text': 'line one\nline two', 'by': 'operator'}))
            event = _event(stream_id, 'USER', wire, 90)
            event['raw']['source'] = 'structured'
            async def discard_broadcast(_frame):
                pass
            if await append_ingested_event(store, discard_broadcast, event, recent_limit=500):
                appended += 1
            await seed_schedules(store)
        if blob_root and session == 'web-gate-1':
            fixtures = [
                ('web-gate-file.pdf', 'application/pdf', b'%PDF synthetic web download', True),
                ('web-gate-file.zip', 'application/zip', b'PK\x03\x04 synthetic web download', True),
                ('web-gate-expired.pdf', 'application/pdf', b'%PDF synthetic missing download', False),
            ]
            for index, (filename, mime, body, present) in enumerate(fixtures, start=100):
                digest = hashlib.sha256(body).hexdigest()
                if present:
                    path = Path(blob_root) / digest[:2] / digest
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(body)
                event = _event(stream_id, 'ASSIST_TEXT', '', index)
                event['attachments'] = [dict(key=digest, mime=mime, size=len(body), filename=filename)]
                if await store.append_session_event(stream_id, event, identity=_identity_key(event), limit=500):
                    appended += 1
        return {"stream_id": stream_id, "events": appended}
    finally:
        store.stop()


async def seed_next_thumbnail(db: str, blob_root: str) -> dict:
    # A real synthetic 48x32 RGB PNG. The wire event has a key and no URI.
    data = base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAADAAAAAgCAIAAADbtmxLAAAAOElEQVR4nO3OMQ0AMAgAMJzsRQCZ3jnBGibIriYV0Kh+K07eFSEkJCQkJCQkJCQkJCQkJCQk9DM0ITYwW0Q3o70AAAAASUVORK5CYII='
    )
    digest = hashlib.sha256(data).hexdigest()
    blob = Path(blob_root) / digest[:2] / digest
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(data)

    store = Store(db)
    store.start()
    try:
        stream_id = 'local:web-gate-1'
        event = _event(stream_id, 'ASSIST_TEXT', 'Synthetic persisted image.', 178)
        event['timestamp'] = _iso(datetime.now(timezone.utc))
        event['attachments'] = [
            dict(key=digest, mime='image/png', size=len(data), width=48, height=32)
        ]
        appended = await store.append_session_event(
            stream_id, event, identity=_identity_key(event), limit=500,
        )
        return {'stream_id': stream_id, 'digest': digest, 'appended': bool(appended)}
    finally:
        store.stop()


def picture_png(width: int, height: int, accent: tuple[int, int, int]) -> bytes:
    """Pure synthetic artwork with a distinct, visible aspect ratio."""
    def chunk(kind, body):
        return (struct.pack(">I", len(body)) + kind + body
                + struct.pack(">I", zlib.crc32(kind + body)))

    colors = [bytes(accent), bytes((20, 40, 53)), bytes((180, 227, 210))]
    rows = [
        b"\x00" + b"".join(colors[(x * 3 // width + y * 3 // height) % 3] for x in range(width))
        for y in range(height)
    ]
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows)))
            + chunk(b"IEND", b""))


async def seed_next_pictures(db: str, blob_root: str) -> dict:
    """Only the three new scenarios opt in; old web seeds are unchanged."""
    images = []
    for filename, width, height, accent in [
        ('fixture-wide.png', 420, 150, (50, 170, 142)),
        ('fixture-tall.png', 150, 420, (172, 102, 190)),
    ]:
        body = picture_png(width, height, accent)
        digest = hashlib.sha256(body).hexdigest()
        location = Path(blob_root) / digest[:2] / digest
        location.parent.mkdir(parents=True, exist_ok=True)
        location.write_bytes(body)
        images.append(dict(key=digest, mime='image/png', bytes=len(body), size=len(body),
                           width=width, height=height, filename=filename, name=filename))
    store = Store(db)
    store.start()
    count = 0
    try:
        for stream, index, text in [
            ('local:web-gate-1', 181, 'Fixture pictures from another chat.'),
            ('local:web-gate-assistant', 182,
             'Fixture picture lane and Fixture picture goal. '
             '[Outside link](https://example.invalid/picture) and [Ordinary designs link](/designs/).'),
        ]:
            event = _event(stream, 'ASSIST_TEXT', text, index)
            event['attachments'] = images
            if await store.append_session_event(stream, event, identity=_identity_key(event), limit=500):
                count += 1
        return {'picture_events_added': count}
    finally:
        store.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--host", default="local")
    parser.add_argument("--session", default="web-gate-1")
    parser.add_argument("--objective", default="web gate fixture")
    parser.add_argument("--token-file")
    parser.add_argument("--blob-root")
    fixture = parser.add_mutually_exclusive_group()
    fixture.add_argument("--next-thumbnail", action="store_true")
    fixture.add_argument("--next-pictures", action="store_true")
    args = parser.parse_args()
    if args.next_thumbnail or args.next_pictures:
        if not args.blob_root:
            parser.error("image fixtures require --blob-root")
        seed_fixture = seed_next_thumbnail if args.next_thumbnail else seed_next_pictures
        result = asyncio.run(seed_fixture(args.db, args.blob_root))
    else:
        result = asyncio.run(seed(args.db, args.host, args.session, args.objective, args.token_file, args.blob_root))
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
