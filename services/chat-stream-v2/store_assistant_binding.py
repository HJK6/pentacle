"""Durable, generation-bound direct assistant binding and rebind receipts."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

import store_lifecycle_authority as lifecycle_authority
from v2_runtime import primary_assistant_name


ASSISTANT_BINDING_DDL = """
CREATE TABLE IF NOT EXISTS v2_assistant_direct_binding (
    name TEXT PRIMARY KEY,
    stream_id TEXT,
    generation TEXT,
    revision INTEGER NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def migrate_binding_to_named(conn: sqlite3.Connection) -> bool:
    """One-time migration: ``id=1`` single-row binding -> ``name``-keyed row.

    Converts the legacy single-assistant table to the two-assistant form,
    seeding the existing row under the primary assistant's name.  Idempotent:
    returns False when the table is already in the named form or absent.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='v2_assistant_direct_binding'"
    ).fetchone()
    if row is None:
        return False
    schema = row[0] if not isinstance(row, sqlite3.Row) else row["sql"]
    if "CHECK(id=1)" not in str(schema):
        return False
    conn.execute("SAVEPOINT assistant_binding_named")
    try:
        conn.execute("ALTER TABLE v2_assistant_direct_binding RENAME TO v2_assistant_direct_binding_previous")
        conn.execute(ASSISTANT_BINDING_DDL)
        conn.execute(
            "INSERT INTO v2_assistant_direct_binding(name,stream_id,generation,revision,updated_at) "
            "SELECT ?,stream_id,generation,revision,updated_at "
            "FROM v2_assistant_direct_binding_previous WHERE id=1",
            (primary_assistant_name(),),
        )
        conn.execute("DROP TABLE v2_assistant_direct_binding_previous")
        conn.execute("RELEASE assistant_binding_named")
    except BaseException:
        conn.execute("ROLLBACK TO assistant_binding_named")
        conn.execute("RELEASE assistant_binding_named")
        raise
    return True


def rollback_binding_to_single(conn: sqlite3.Connection) -> bool:
    """Reverse of :func:`migrate_binding_to_named` for the rollback path.

    Restores the legacy ``id INTEGER PRIMARY KEY CHECK(id=1)`` single-row form
    from the primary assistant's row, discarding any other named rows.
    Idempotent: returns False when the table is already single-row or absent.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='v2_assistant_direct_binding'"
    ).fetchone()
    if row is None:
        return False
    schema = row[0] if not isinstance(row, sqlite3.Row) else row["sql"]
    if "CHECK(id=1)" in str(schema):
        return False
    conn.execute("SAVEPOINT assistant_binding_single")
    try:
        conn.execute("ALTER TABLE v2_assistant_direct_binding RENAME TO v2_assistant_direct_binding_named")
        conn.execute(
            "CREATE TABLE v2_assistant_direct_binding ("
            "id INTEGER PRIMARY KEY CHECK(id=1),stream_id TEXT,generation TEXT,"
            "revision INTEGER NOT NULL,updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO v2_assistant_direct_binding(id,stream_id,generation,revision,updated_at) "
            "SELECT 1,stream_id,generation,revision,updated_at "
            "FROM v2_assistant_direct_binding_named WHERE name=?",
            (primary_assistant_name(),),
        )
        conn.execute("DROP TABLE v2_assistant_direct_binding_named")
        conn.execute("RELEASE assistant_binding_single")
    except BaseException:
        conn.execute("ROLLBACK TO assistant_binding_single")
        conn.execute("RELEASE assistant_binding_single")
        raise
    return True
ASSISTANT_COMPOSITE_TELL_QUEUE_DDL = """
CREATE TABLE IF NOT EXISTS v2_assistant_composite_tell_queue (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    tell_id TEXT NOT NULL UNIQUE,
    from_stream_id TEXT NOT NULL,
    body TEXT NOT NULL,
    request_id TEXT NOT NULL,
    service_ingress_body TEXT,
    verified_from_stream_id TEXT,
    verified_generation TEXT,
    created_at TEXT NOT NULL
)
"""
SCOPED_OWNERSHIP_DDL = """
CREATE TABLE IF NOT EXISTS v2_scoped_ownership (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    credential_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(kind, key)
)
"""
ASSISTANT_REBIND_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS v2_assistant_rebind_audit (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    actor_stream_id TEXT NOT NULL,
    actor_generation TEXT NOT NULL,
    old_binding_json TEXT NOT NULL,
    new_binding_json TEXT,
    outcome TEXT NOT NULL,
    receipt_json TEXT,
    created_at TEXT NOT NULL,
    binding_name TEXT
)
"""
ASSISTANT_REBIND_AUDIT_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_v2_assistant_rebind_request "
    "ON v2_assistant_rebind_audit(request_id, audit_id)"
)
ASSISTANT_HANDOFF_PROOF_DDL = """
CREATE TABLE IF NOT EXISTS v2_assistant_direct_handoff_proofs (
    successor_stream_id TEXT NOT NULL,
    successor_generation TEXT NOT NULL,
    predecessor_stream_id TEXT NOT NULL,
    predecessor_generation TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(successor_stream_id, successor_generation)
)
"""
ASSISTANT_RESTORE_EPISODE_DDL = """
CREATE TABLE IF NOT EXISTS v2_assistant_restore_episode (
    episode_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    stream_id TEXT NOT NULL,
    generation TEXT NOT NULL,
    expected_revision INTEGER NOT NULL,
    claude_session_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT,
    effort TEXT,
    trigger TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT,
    attempt_seq INTEGER NOT NULL DEFAULT 0,
    budget_epoch INTEGER NOT NULL DEFAULT 1,
    budget_used INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    spawn_key TEXT,
    attempt_generation TEXT,
    attempt_started_at TEXT,
    last_generation TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    grant_stream_id TEXT,
    grant_generation TEXT,
    grant_revision INTEGER,
    grant_carry TEXT,
    UNIQUE(name, stream_id, generation)
)
"""
#: The lifecycle-manager grant an automatic episode found on its dead seat
#: (stream, generation, revision), and what the bind did with it.
RESTORE_GRANT_COLUMNS = (
    ("grant_stream_id", "TEXT"), ("grant_generation", "TEXT"),
    ("grant_revision", "INTEGER"), ("grant_carry", "TEXT"),
)


def migrate_restore_episode_grant_columns(conn: sqlite3.Connection) -> None:
    """Add the grant columns to an episode table created before they existed."""
    present = {row[1] for row in conn.execute("PRAGMA table_info(v2_assistant_restore_episode)")}
    for column, kind in RESTORE_GRANT_COLUMNS:
        if column not in present:
            conn.execute(f"ALTER TABLE v2_assistant_restore_episode ADD COLUMN {column} {kind}")


ASSISTANT_RESTORE_ACTIVE_INDEX_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_v2_assistant_restore_active "
    "ON v2_assistant_restore_episode(name) "
    "WHERE state IN ('pending','spawning','spawned','bound')"
)
ASSISTANT_RESTORE_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS v2_assistant_restore_audit (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_id INTEGER,
    attempt_seq INTEGER NOT NULL DEFAULT 0,
    event TEXT NOT NULL,
    outcome TEXT,
    detail_json TEXT,
    request_id TEXT,
    created_at TEXT NOT NULL
)
"""
ASSISTANT_RESTORE_AUDIT_REQUEST_INDEX_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_v2_assistant_restore_audit_request "
    "ON v2_assistant_restore_audit(request_id) WHERE request_id IS NOT NULL"
)
RESTORE_ACTIVE_STATES = ("pending", "spawning", "spawned", "bound")
RESTORE_TERMINAL_STATES = ("restored", "superseded", "degraded")
RESTORE_ACTOR = "daemon:assistant-restore"


_STREAM_RE = re.compile(r"[a-z][a-z0-9_-]*:[A-Za-z0-9_.:-]+\Z")
_GENERATION_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _binding_conn(
    conn: sqlite3.Connection, env_binding: dict[str, str], *, name: str | None = None,
    include_target: bool = True,
) -> dict[str, Any]:
    name = name or primary_assistant_name()
    # ``include_target`` resolves the bound seat row for diagnostic
    # provider/model/effort fields.  Per-event callers on the ingest hot path
    # (the prose mirror) pass ``False`` to skip that extra sessions JOIN when
    # they only need the effective stream/generation/source.
    row = conn.execute(
        "SELECT stream_id,generation,revision FROM v2_assistant_direct_binding WHERE name=?",
        (name,),
    ).fetchone()
    revision = int(row["revision"]) if row else 0
    if row and bool(row["stream_id"]) != bool(row["generation"]):
        raise ValueError("assistant_binding_corrupt")
    if row and row["stream_id"]:
        pair = {"stream_id": row["stream_id"], "generation": row["generation"]}
        source = "durable"
    else:
        pair = dict(env_binding)
        source = "env" if pair.get("stream_id") and pair.get("generation") else "unconfigured"
    if source != "unconfigured" and (
        not _STREAM_RE.fullmatch(str(pair.get("stream_id") or ""))
        or not _GENERATION_RE.fullmatch(str(pair.get("generation") or ""))
    ):
        raise ValueError("assistant_binding_corrupt")
    target = (_seat_conn(conn, str(pair.get("stream_id") or ""))
              if include_target and source != "unconfigured" else None)
    return {"source": source, "stream_id": pair.get("stream_id") or "",
            "generation": pair.get("generation") or "", "revision": revision,
            "effective_provider": (target or {}).get("provider"),
            "effective_model": (target or {}).get("effective_model"),
            "effective_effort": (target or {}).get("effective_effort")}


def _seat_conn(conn: sqlite3.Connection, stream_id: str) -> dict[str, Any] | None:
    host, sep, name = stream_id.partition(":")
    if not sep:
        return None
    row = conn.execute(
        "SELECT s.*,g.generation AS session_generation FROM sessions s "
        "LEFT JOIN v2_session_generations g ON g.host=s.host AND g.session_name=s.session_name "
        "WHERE s.host=? AND s.session_name=?", (host, name),
    ).fetchone()
    return dict(row) if row else None



def _route_binding_conn(conn, expected, env_binding):
    """Admission/dispatch CAS against the daemon's observed named binding."""
    current = _binding_conn(conn, env_binding, name=expected["name"], include_target=False)
    if any(current[k] != expected[k] for k in ("stream_id", "generation", "revision")):
        raise ValueError("assistant_route_binding_changed")


def _route_continuation_conn(conn, origin, target, *, transfer_successor=None):
    """Exact existing lineage only; an ordinary rebind grants no old input."""
    pair = (target["stream_id"], target["generation"])
    old = (origin["stream_id"], origin["generation"])
    if pair == old:
        return False
    original_row = _seat_conn(conn, old[0])
    if (original_row and original_row["session_generation"] == old[1]
            and original_row.get("close_kind") not in (None, "", "handed_off")):
        return False
    if transfer_successor is not None and tuple(transfer_successor) == pair:
        return True  # Read-only Store.transfer_successor result, committed and immutable.
    if conn.execute(
        "SELECT 1 FROM v2_assistant_restore_episode WHERE name=? AND stream_id=? AND generation=? "
        "AND expected_revision=? AND last_generation=? AND state IN ('bound','restored')",
        (origin["name"], old[0], old[1], origin["revision"], pair[1]),
    ).fetchone() and pair[0] == old[0]:
        return True
    return bool(conn.execute(
        "SELECT 1 FROM v2_assistant_direct_handoff_proofs WHERE predecessor_stream_id=? "
        "AND predecessor_generation=? AND successor_stream_id=? AND successor_generation=?",
        (*old, *pair),
    ).fetchone())


def _route_holder_snapshot_conn(conn, stream_id, observed):
    """Identity/lifecycle equality, including an explicitly absent holder."""
    row = _seat_conn(conn, stream_id)
    if row is None or observed is None:
        if row is not observed:
            raise ValueError("assistant_recovery_observation_changed")
        return
    keys = ("session_generation", "status", "closed_at", "close_kind", "presumed_dead_at",
            "dead_open_closed_at")
    def observer(value):
        return json.loads(value) if isinstance(value, str) and value else value
    if (any(row.get(k) != observed.get(k) for k in keys)
            or observer(row.get("observer_binding")) != observer(observed.get("observer_binding"))):
        raise ValueError("assistant_recovery_observation_changed")


def _route_death_snapshot_conn(conn, origin, observed):
    _route_holder_snapshot_conn(conn, origin["stream_id"], observed)
    if observed is None or observed["session_generation"] != origin["generation"]:
        raise ValueError("assistant_recovery_generation_changed")


def _live_seat(row: dict[str, Any] | None, *, target: bool = False) -> None:
    if row is None:
        raise ValueError("assistant_rebind_target_unknown" if target else "assistant_rebind_actor_unknown")
    if row["status"] != "open" or row["closed_at"] or row["pane_status"] != "pane_alive":
        raise ValueError("assistant_rebind_target_closed" if target else "assistant_rebind_actor_closed")
    if not row["session_generation"]:
        raise ValueError("assistant_rebind_generation_unavailable")
    if target and row.get("no_connectors", 0) != 0:
        # Its replacement would start with the account's tools.
        raise ValueError("assistant_rebind_target_no_connectors")


def _configured_spec_authorized(
    row: dict[str, Any], authorized_spec_ids: frozenset[str], *, allow_hidden: bool = False,
    same_seat_restore: bool = False,
) -> bool:
    if (not authorized_spec_ids or row.get("parent_stream_id")
            or row.get("visibility") not in ({"default", "hidden"} if allow_hidden else {"default"})
            or (row.get("handoff_from_stream_id") and not same_seat_restore)):
        return False
    try:
        qualified = row.get("qualified_spec_ids") or []
        provenance = row.get("spec_binding_provenance") or []
        if isinstance(qualified, str):
            qualified = json.loads(qualified)
        if isinstance(provenance, str):
            provenance = json.loads(provenance)
    except (TypeError, ValueError):
        return False
    if not isinstance(qualified, list) or not isinstance(provenance, list):
        return False
    matching = authorized_spec_ids.intersection(item for item in qualified if isinstance(item, str))
    return bool(matching) and any(
        isinstance(item, dict) and isinstance(item.get("spec_id"), str) and item["spec_id"] in matching
        and isinstance(item.get("provenance"), str)
        and item.get("provenance") in (
            {"spawn_explicit", "drive_explicit", "handoff_inherited"}
            if same_seat_restore else {"spawn_explicit", "drive_explicit"}
        )
        and isinstance(item.get("granting_principal"), str) and item["granting_principal"].strip()
        and isinstance(item.get("granted_at"), str) and item["granted_at"].strip()
        for item in provenance
    )


def front_desk_aliases_conn(conn: sqlite3.Connection, front_desk: dict[str, Any] | None) -> set[str]:
    """Seat ids the daemon's own records prove were bound as the primary FD.

    Sources: the primary env pin and binding row, and lifecycle
    binding-change and legacy grant-move audit rows (primary-only), less any
    seat bound to another assistant name. Rebind audit rows name no
    assistant, so they are never evidence. Never role, title or message
    text. Historical ids are tell aliases only; they confer no authority.
    """
    if not front_desk:
        return set()
    name = front_desk["name"]
    aliases: set[str] = set()
    env_stream = str((front_desk.get("env_binding") or {}).get("stream_id") or "")
    if env_stream:
        aliases.add(env_stream)
    other: set[str] = set()
    for row in conn.execute("SELECT name,stream_id FROM v2_assistant_direct_binding"):
        if row[1]:
            (aliases if row[0] == name else other).add(str(row[1]))
    for row in conn.execute(
            "SELECT prior_stream_id,target_stream_id FROM v2_lifecycle_authority_audit WHERE result='applied' "
            "AND action IN ('fd_binding_change','host_transfer','handoff_transfer')"):
        aliases.update(str(v) for v in row if v)
    return aliases - other


class AssistantBindingStoreMixin:
    async def front_desk_aliases(self) -> set[str]:
        def _op(conn: sqlite3.Connection) -> set[str]:
            return front_desk_aliases_conn(conn, lifecycle_authority.configured(conn))
        return await self.submit(_op)

    async def record_scoped_owner(self, *, kind: str, key: str, credential_id: str) -> None:
        """Bind a blob sha or request id to the scoped credential that created it.

        First writer wins (INSERT OR IGNORE), so an existing owner is never
        reassigned by a later credential.
        """
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT OR IGNORE INTO v2_scoped_ownership(kind,key,credential_id,created_at) "
                "VALUES(?,?,?,?)", (kind, key, credential_id, _stamp()),
            )
            conn.commit()
        await self.submit(_op)

    async def scoped_owner(self, *, kind: str, key: str) -> str | None:
        def _op(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT credential_id FROM v2_scoped_ownership WHERE kind=? AND key=?", (kind, key),
            ).fetchone()
            return str(row[0]) if row else None
        return await self.submit(_op)

    async def blob_referenced_in_stream(self, *, sha: str, stream_id: str) -> bool:
        """Only validated publication provenance grants another uploader's bytes.

        Transcript/import/event.push content is not authorization, even when it
        has attachment-shaped fields. The reference row is inserted atomically
        by the authorized publication path after ready-receipt/byte validation.
        Unknown historical envelopes fail closed; own uploads use ownership.
        """
        if not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{64}', sha):
            return False
        def _op(conn: sqlite3.Connection) -> bool:
            return conn.execute(
                """SELECT 1 FROM v2_attachment_refs AS reference
                JOIN v2_assistant_composite_publications AS publication
                  ON publication.publication_key=reference.owner_id
                 AND publication.stream_id=reference.stream_id
                JOIN v2_attachment_uploads AS upload
                  ON upload.upload_id=reference.upload_id
                 AND upload.blob_sha=reference.blob_sha
                WHERE reference.owner_kind='publication'
                  AND reference.stream_id=? AND reference.blob_sha=?
                  AND upload.state='ready' AND upload.purpose='chat_attachment'
                LIMIT 1""", (stream_id, sha),
            ).fetchone() is not None
        return await self.submit(_op)

    async def enqueue_composite_tell(
        self, *, name: str, tell_id: str, from_stream_id: str, body: str, request_id: str,
        service_ingress_body: str | None = None,
        verified_from_stream_id: str | None = None, verified_generation: str | None = None,
    ) -> dict[str, Any]:
        """Durably queue one composite tell received while the binding is unbound.

        Ordered by insertion ``seq``; idempotent by ``tell_id`` so a retried
        enqueue after a lost reply does not duplicate.
        """
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                prior = conn.execute(
                    "SELECT seq FROM v2_assistant_composite_tell_queue WHERE tell_id=?", (tell_id,),
                ).fetchone()
                if prior is not None:
                    conn.commit()
                    return {"queued": True, "duplicate": True}
                conn.execute(
                    "INSERT INTO v2_assistant_composite_tell_queue"
                    "(name,tell_id,from_stream_id,body,request_id,service_ingress_body,verified_from_stream_id,verified_generation,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (name, tell_id, from_stream_id, body, request_id, service_ingress_body,
                     verified_from_stream_id, verified_generation, _stamp()),
                )
                conn.commit()
                return {"queued": True, "duplicate": False}
            except BaseException:
                conn.rollback()
                raise
        return await self.submit(_op)

    async def claim_composite_tells(self, *, name: str) -> list[dict[str, Any]]:
        """Return this assistant's queued tells in insertion order."""
        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            return [dict(r) for r in conn.execute(
                "SELECT seq,tell_id,from_stream_id,body,request_id,service_ingress_body,verified_from_stream_id,verified_generation FROM v2_assistant_composite_tell_queue "
                "WHERE name=? ORDER BY seq", (name,),
            ).fetchall()]
        return await self.submit(_op)

    async def delete_composite_tell(self, *, seq: int) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM v2_assistant_composite_tell_queue WHERE seq=?", (seq,))
            conn.commit()
        await self.submit(_op)

    async def get_assistant_binding(
        self, *, env_binding: dict[str, str], name: str | None = None,
    ) -> dict[str, Any]:
        return await self.submit(lambda conn: _binding_conn(conn, env_binding, name=name))

    async def rebind_assistant(
        self, *, env_binding: dict[str, str], actor_stream_id: str, actor_generation: str,
        target_stream_id: str | None, target_generation: str | None,
        request_id: str, expected_revision: int, clear: bool = False,
        authorized_spec_ids: frozenset[str] = frozenset(), name: str | None = None,
        also: Any = None, owner_restart: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """``also(conn)`` writes what must change together with the binding, in the same transaction."""
        name = name or primary_assistant_name()
        # The revision is a compare-and-swap observation, not caller intent.
        # A retry after a lost reply may observe the newly committed revision.
        payload = {"target": target_stream_id or "", "generation": target_generation or "",
                   "clear": clear}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            old: dict[str, Any] = {}
            try:
                old = _binding_conn(conn, env_binding, name=name)
                prior = conn.execute(
                    "SELECT payload_digest,actor_stream_id,actor_generation,receipt_json,outcome "
                    "FROM v2_assistant_rebind_audit "
                    "WHERE request_id=? ORDER BY audit_id LIMIT 1", (request_id,),
                ).fetchone()
                if prior:
                    if (prior["payload_digest"] != digest
                            or prior["actor_stream_id"] != actor_stream_id
                            or prior["actor_generation"] != actor_generation):
                        raise ValueError("assistant_rebind_request_conflict")
                    receipt = json.loads(prior["receipt_json"] or "{}")
                    if prior["outcome"] != "ok":
                        raise ValueError(prior["outcome"])
                    conn.commit()
                    return {**receipt, "duplicate": True}
                if not isinstance(expected_revision, int) or expected_revision != old["revision"]:
                    raise ValueError("assistant_rebind_stale_revision")
                actor = _seat_conn(conn, actor_stream_id)
                _live_seat(actor)
                if actor["session_generation"] != actor_generation:
                    raise ValueError("assistant_rebind_actor_generation_mismatch")
                handoff_proved = False
                if actor_stream_id != old["stream_id"] or actor_generation != old["generation"]:
                    if owner_restart is not None:
                        _route_death_snapshot_conn(conn, old, owner_restart)
                        claim = conn.execute(
                            "SELECT 1 FROM v2_handoff_successors WHERE source_stream_id=? AND source_generation=? "
                            "AND host=? AND session_name=? AND successor_generation=? AND idempotency_key=?",
                            (old["stream_id"], old["generation"], actor["host"], actor["session_name"],
                             actor_generation, request_id)).fetchone()
                        if (not claim or clear or actor["handoff_from_stream_id"] != old["stream_id"]
                                or actor["role"] != owner_restart["role"]
                                or (target_stream_id, target_generation) != (actor_stream_id, actor_generation)):
                            raise ValueError("assistant_rebind_unauthorized")
                        conn.execute("INSERT OR IGNORE INTO v2_assistant_direct_handoff_proofs "
                                     "(successor_stream_id,successor_generation,predecessor_stream_id,"
                                     "predecessor_generation,created_at) VALUES (?,?,?,?,?)",
                                     (actor_stream_id, actor_generation, old["stream_id"], old["generation"], _stamp()))
                    handoff = conn.execute(
                        "SELECT 1 FROM v2_assistant_direct_handoff_proofs "
                        "WHERE successor_stream_id=? AND successor_generation=? "
                        "AND predecessor_stream_id=? AND predecessor_generation=?",
                        (actor_stream_id, actor_generation, old["stream_id"], old["generation"]),
                    ).fetchone()
                    if handoff is None and not _configured_spec_authorized(
                        actor, authorized_spec_ids, allow_hidden=name == primary_assistant_name(),
                        same_seat_restore=(actor_stream_id == old["stream_id"]
                                           and target_stream_id == actor_stream_id and not clear),
                    ):
                        raise ValueError("assistant_rebind_unauthorized")
                    handoff_proved = handoff is not None
                else:
                    # The bound FD never rebinds or clears itself. It may only undo
                    # the rebind that bound it (recovery rollback), once, while unretired:
                    # a row whose actor was its own old binding is a rollback and anchors none.
                    from store_host_transfer import authority_state
                    replaced = conn.execute(
                        "SELECT old_binding_json FROM v2_assistant_rebind_audit WHERE outcome='ok' AND binding_name=? "
                        "AND json_extract(new_binding_json,'$.stream_id')=? AND json_extract(new_binding_json,'$.generation')=? "
                        "AND json_extract(new_binding_json,'$.revision')=? AND NOT (actor_stream_id=json_extract("
                        "old_binding_json,'$.stream_id') AND actor_generation=json_extract(old_binding_json,'$.generation')) "
                        "ORDER BY audit_id DESC LIMIT 1",
                        (name, old["stream_id"], old["generation"], old["revision"]),
                    ).fetchone()
                    replaced = json.loads(replaced[0]) if replaced else {}
                    live = (_seat_conn(conn, str(target_stream_id or "")) or {}).get("session_generation")
                    if (clear or not replaced.get("stream_id") or authority_state(conn, actor_stream_id, actor_generation)
                            or (replaced["stream_id"], replaced.get("generation")) != (target_stream_id, target_generation or live)):
                        raise ValueError("assistant_rebind_unauthorized")
                if clear:
                    if old["source"] != "durable":
                        raise ValueError("assistant_rebind_clear_unavailable")
                    selected = dict(env_binding)
                    env_target = _seat_conn(conn, selected.get("stream_id") or "")
                    try:
                        _live_seat(env_target, target=True)
                    except ValueError as exc:
                        raise ValueError("assistant_rebind_clear_env_unusable") from exc
                    if env_target["session_generation"] != selected.get("generation"):
                        raise ValueError("assistant_rebind_clear_env_unusable")
                    new = {"stream_id": selected["stream_id"], "generation": selected["generation"],
                           "source": "env", "revision": old["revision"] + 1}
                    stored_stream = stored_generation = None
                else:
                    if not _STREAM_RE.fullmatch(str(target_stream_id or "")):
                        raise ValueError("assistant_rebind_target_invalid")
                    target = _seat_conn(conn, str(target_stream_id))
                    _live_seat(target, target=True)
                    if target["routing_integrity"] == "mismatch":
                        raise ValueError("assistant_rebind_target_integrity_mismatch")
                    if not target["provider"] or not target["effective_model"] or not target["effective_effort"]:
                        raise ValueError("assistant_rebind_target_tuple_unknown")
                    if target_generation and target_generation != target["session_generation"]:
                        raise ValueError("assistant_rebind_generation_mismatch")
                    stored_stream = str(target_stream_id)
                    stored_generation = str(target["session_generation"])
                    new = {"stream_id": stored_stream, "generation": stored_generation,
                           "source": "durable", "revision": old["revision"] + 1,
                           "effective_provider": target["provider"],
                           "effective_model": target["effective_model"],
                           "effective_effort": target["effective_effort"]}
                stamp = _stamp()
                conn.execute(
                    "INSERT INTO v2_assistant_direct_binding(name,stream_id,generation,revision,updated_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                    "stream_id=excluded.stream_id,generation=excluded.generation,"
                    "revision=excluded.revision,updated_at=excluded.updated_at",
                    (name, stored_stream, stored_generation, new["revision"], stamp),
                )
                receipt = {"type": "assistant.rebind.ok", "request_id": request_id,
                           "old_binding": old, "new_binding": new, "duplicate": False}
                conn.execute(
                    "INSERT INTO v2_assistant_rebind_audit(request_id,payload_digest,actor_stream_id,"
                    "actor_generation,old_binding_json,new_binding_json,outcome,receipt_json,created_at,binding_name) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (request_id, digest, actor_stream_id, actor_generation, json.dumps(old),
                     json.dumps(new), "ok", json.dumps(receipt), stamp, name),
                )
                if name == primary_assistant_name():
                    lifecycle_authority.binding_change(
                        conn, old=old, new=new, binding_revision=new["revision"], actor_kind="seat",
                        actor_identity=actor_stream_id, actor_generation=actor_generation,
                        reason="managed handoff" if handoff_proved else "assistant rebind",
                        request_id=request_id)
                if also is not None:
                    also(conn)
                conn.commit()
                return receipt
            except ValueError as exc:
                # A refusal after the first write keeps none of it, only its audit row.
                conn.rollback()
                conn.execute("BEGIN IMMEDIATE")
                code = str(exc)
                stamp = _stamp()
                conn.execute(
                    "INSERT INTO v2_assistant_rebind_audit(request_id,payload_digest,actor_stream_id,"
                    "actor_generation,old_binding_json,new_binding_json,outcome,receipt_json,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (request_id, digest, actor_stream_id, actor_generation, json.dumps(old),
                     None, code, json.dumps({"error_code": code}), stamp),
                )
                conn.commit()
                return {"error_code": code}
            except BaseException:
                conn.rollback()
                raise

        async with self.front_desk_fence(), self.session_graph_lock:
            result = await self.submit(_op)
        if result.get("error_code"):
            raise ValueError(result["error_code"])
        return result

    async def recover_assistant_binding(
        self, *, name: str, target_stream_id: str, target_generation: str = "",
    ) -> dict[str, Any]:
        """Daemon-owned recovery rebind (no client/actor path).

        Used by Daff recovery after it respawns the seat: the predecessor is dead
        so the normal handoff-proof authorization cannot apply.  Validates the new
        seat is live, then points the named binding at it and bumps the revision.
        """
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                target = _seat_conn(conn, target_stream_id)
                _live_seat(target, target=True)
                if target_generation and target["session_generation"] != target_generation:
                    raise ValueError("assistant_rebind_generation_mismatch")
                old = _binding_conn(conn, {"stream_id": "", "generation": ""},
                                    name=name, include_target=False)
                generation = str(target["session_generation"])
                revision = int(old["revision"]) + 1
                conn.execute(
                    "INSERT INTO v2_assistant_direct_binding(name,stream_id,generation,revision,updated_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                    "stream_id=excluded.stream_id,generation=excluded.generation,"
                    "revision=excluded.revision,updated_at=excluded.updated_at",
                    (name, target_stream_id, generation, revision, _stamp()),
                )
                if name == primary_assistant_name():
                    lifecycle_authority.binding_change(
                        conn, old=old, new={"stream_id": target_stream_id, "generation": generation},
                        binding_revision=revision, actor_kind="daemon", actor_identity="daemon:assistant-recovery",
                        actor_generation=None, reason="daemon recovery rebind", request_id=None)
                conn.commit()
                return {"stream_id": target_stream_id, "generation": generation, "revision": revision}
            except BaseException:
                conn.rollback()
                raise
        async with self.front_desk_fence(), self.session_graph_lock:
            return await self.submit(_op)

    # -- daemon-owned restore of the bound seat (assistant_restore.py) --------
    # Every episode transition and its audit row share one transaction, and
    # every transition is a compare-and-set on (state, attempt_seq).

    async def restore_active_episode(self, *, name: str) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM v2_assistant_restore_episode WHERE name=? "
                "AND state IN ('pending','spawning','spawned','bound')", (name,),
            ).fetchone()
            return dict(row) if row else None
        return await self.submit(_op)

    async def restore_episode(self, *, episode_id: int) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM v2_assistant_restore_episode WHERE episode_id=?", (episode_id,),
            ).fetchone()
            return dict(row) if row else None
        return await self.submit(_op)

    async def restore_episode_for_binding(
        self, *, name: str, stream_id: str, generation: str,
    ) -> dict[str, Any] | None:
        """The episode about this binding: the one for its dead generation, or
        the restored one whose resume produced it."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM v2_assistant_restore_episode WHERE name=? AND stream_id=? "
                "AND (generation=? OR (state='restored' AND last_generation=?)) "
                "ORDER BY episode_id DESC LIMIT 1", (name, stream_id, generation, generation),
            ).fetchone()
            return dict(row) if row else None
        return await self.submit(_op)

    async def restore_audit_rows(self, *, episode_id: int | None = None) -> list[dict[str, Any]]:
        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if episode_id is None:
                rows = conn.execute("SELECT * FROM v2_assistant_restore_audit ORDER BY audit_id")
            else:
                rows = conn.execute(
                    "SELECT * FROM v2_assistant_restore_audit WHERE episode_id=? ORDER BY audit_id",
                    (episode_id,),
                )
            return [dict(r) for r in rows.fetchall()]
        return await self.submit(_op)

    async def restore_record_degraded_notice(
        self, *, episode_id: int, budget_epoch: int, notification_id: str,
    ) -> bool:
        """Receipt for an already durable warning; one per episode/budget epoch."""
        def _op(conn: sqlite3.Connection) -> bool:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                episode = conn.execute(
                    "SELECT * FROM v2_assistant_restore_episode WHERE episode_id=?", (episode_id,),
                ).fetchone()
                if (episode is None or episode["state"] != "degraded"
                        or int(episode["budget_epoch"]) != budget_epoch):
                    return False
                prior = conn.execute(
                    "SELECT detail_json FROM v2_assistant_restore_audit WHERE episode_id=? "
                    "AND event='degraded_notice_published'", (episode_id,),
                ).fetchall()
                if any(json.loads(r["detail_json"] or "{}").get("budget_epoch") == budget_epoch for r in prior):
                    return False
                conn.execute(
                    "INSERT INTO v2_assistant_restore_audit"
                    "(episode_id,attempt_seq,event,outcome,detail_json,created_at) "
                    "VALUES(?,?,'degraded_notice_published','ok',?,?)",
                    (episode_id, episode["attempt_seq"], json.dumps({
                        "notification_id": notification_id, "budget_epoch": budget_epoch,
                    }), _stamp()),
                )
                return True
        return await self.submit(_op)

    async def restore_request_receipt(self, *, request_id: str) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT detail_json FROM v2_assistant_restore_audit WHERE request_id=?", (request_id,),
            ).fetchone()
            return json.loads(row["detail_json"] or "{}") if row else None
        return await self.submit(_op)

    async def restore_record_request(
        self, *, request_id: str, episode_id: int | None, outcome: str, detail: dict[str, Any],
    ) -> bool:
        """Record an operator request that changed nothing; False on a replay."""
        def _op(conn: sqlite3.Connection) -> bool:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = conn.execute(
                    "INSERT OR IGNORE INTO v2_assistant_restore_audit"
                    "(episode_id,attempt_seq,event,outcome,detail_json,request_id,created_at) "
                    "VALUES(?,0,'manual_request',?,?,?,?)",
                    (episode_id, outcome, json.dumps(detail), request_id, _stamp()),
                ).rowcount
                conn.commit()
                return bool(changed)
            except BaseException:
                conn.rollback()
                raise
        return await self.submit(_op)

    async def restore_create_episode(
        self, *, name: str, stream_id: str, generation: str, expected_revision: int,
        claude_session_id: str, provider: str, model: str, effort: str, trigger: str,
        request_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Insert one pending episode with its audit row; None when one exists."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                stamp = _stamp()
                # Authority follows the binding; nothing is captured to carry.
                # The legacy grant columns stay for old readers.
                captured = (None, None, None)
                try:
                    cursor = conn.execute(
                        "INSERT OR IGNORE INTO v2_assistant_restore_episode"
                        "(name,stream_id,generation,expected_revision,claude_session_id,provider,"
                        "model,effort,trigger,state,last_generation,next_attempt_at,created_at,updated_at,"
                        "grant_stream_id,grant_generation,grant_revision) "
                        "VALUES(?,?,?,?,?,?,?,?,?,'pending',?,?,?,?,?,?,?)",
                        (name, stream_id, generation, int(expected_revision), claude_session_id,
                         provider, model, effort, trigger, generation, stamp, stamp, stamp, *captured),
                    )
                except sqlite3.IntegrityError:
                    # Another non-terminal episode already holds this name.
                    conn.rollback()
                    return None
                if not cursor.rowcount:
                    conn.rollback()
                    return None
                episode_id = int(cursor.lastrowid)
                detail = {"stream_id": stream_id, "generation": generation,
                          "expected_revision": int(expected_revision), "trigger": trigger,
                          "grant_revision": captured[2]}
                conn.execute(
                    "INSERT INTO v2_assistant_restore_audit"
                    "(episode_id,attempt_seq,event,outcome,detail_json,request_id,created_at) "
                    "VALUES(?,0,'episode_created',?,?,?,?)",
                    (episode_id, trigger, json.dumps(detail), None, stamp),
                )
                if request_id:
                    conn.execute(
                        "INSERT INTO v2_assistant_restore_audit"
                        "(episode_id,attempt_seq,event,outcome,detail_json,request_id,created_at) "
                        "VALUES(?,0,'manual_request','restore',?,?,?)",
                        (episode_id, json.dumps({"action": "restore", "episode_id": episode_id,
                                                 "effect": "episode_created"}), request_id, stamp),
                    )
                row = conn.execute(
                    "SELECT * FROM v2_assistant_restore_episode WHERE episode_id=?", (episode_id,),
                ).fetchone()
                conn.commit()
                return dict(row)
            except BaseException:
                conn.rollback()
                raise
        return await self.submit(_op)

    async def restore_transition(
        self, *, episode_id: int, expect_state: str, expect_attempt_seq: int,
        fields: dict[str, Any], audits: list[tuple[str, str | None, dict[str, Any]]],
        request_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Compare-and-set one episode transition with its audit rows.

        Returns the updated episode, or None when another actor moved it (the
        state or attempt sequence no longer match) and nothing was written.
        """
        allowed = {
            "state", "reason", "attempt_seq", "budget_epoch", "budget_used", "next_attempt_at",
            "spawn_key", "attempt_generation", "attempt_started_at", "last_generation", "trigger",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"restore_transition_fields_invalid: {sorted(unknown)}")

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                stamp = _stamp()
                columns = list(fields)
                assignments = ",".join(f"{column}=?" for column in columns)
                changed = conn.execute(
                    f"UPDATE v2_assistant_restore_episode SET {assignments}"
                    f"{',' if assignments else ''}updated_at=? "
                    "WHERE episode_id=? AND state=? AND attempt_seq=?",
                    (*[fields[c] for c in columns], stamp, episode_id, expect_state,
                     int(expect_attempt_seq)),
                ).rowcount
                if not changed:
                    conn.rollback()
                    return None
                row = dict(conn.execute(
                    "SELECT * FROM v2_assistant_restore_episode WHERE episode_id=?", (episode_id,),
                ).fetchone())
                for index, (event, outcome, detail) in enumerate(audits):
                    conn.execute(
                        "INSERT INTO v2_assistant_restore_audit"
                        "(episode_id,attempt_seq,event,outcome,detail_json,request_id,created_at) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (episode_id, int(row["attempt_seq"]), event, outcome, json.dumps(detail),
                         request_id if index == 0 else None, stamp),
                    )
                conn.commit()
                return row
            except BaseException:
                conn.rollback()
                raise
        return await self.submit(_op)

    async def restore_note_uncertain(self, *, episode_id: int, attempt_seq: int) -> bool:
        """Write the one `uncertain` outcome row an unresolved attempt gets."""
        def _op(conn: sqlite3.Connection) -> bool:
            conn.execute("BEGIN IMMEDIATE")
            try:
                prior = conn.execute(
                    "SELECT 1 FROM v2_assistant_restore_audit WHERE episode_id=? AND attempt_seq=? "
                    "AND event='attempt_outcome' AND outcome='uncertain'", (episode_id, attempt_seq),
                ).fetchone()
                current = conn.execute(
                    "SELECT state,attempt_seq FROM v2_assistant_restore_episode WHERE episode_id=?",
                    (episode_id,),
                ).fetchone()
                if (prior is not None or current is None or current["state"] != "spawning"
                        or int(current["attempt_seq"]) != int(attempt_seq)):
                    conn.rollback()
                    return False
                conn.execute(
                    "INSERT INTO v2_assistant_restore_audit"
                    "(episode_id,attempt_seq,event,outcome,detail_json,request_id,created_at) "
                    "VALUES(?,?,'attempt_outcome','uncertain','{}',NULL,?)",
                    (episode_id, int(attempt_seq), _stamp()),
                )
                conn.commit()
                return True
            except BaseException:
                conn.rollback()
                raise
        return await self.submit(_op)

    async def restore_assistant_binding(
        self, *, episode_id: int, env_binding: dict[str, str],
    ) -> dict[str, Any]:
        """Point the binding at the seat this episode resumed, by compare-and-set.

        One transaction decides and records the outcome: ``ok`` (binding moved
        to the resumed generation at revision+1), ``duplicate`` (already bound
        by this episode), ``superseded`` (the binding is no longer the one the
        episode started from: an operator choice is never overwritten) or
        ``holder_lost`` (the resumed seat is not live at its generation).
        """
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                found = conn.execute(
                    "SELECT * FROM v2_assistant_restore_episode WHERE episode_id=?", (episode_id,),
                ).fetchone()
                if found is None:
                    raise ValueError("assistant_restore_episode_unknown")
                episode = dict(found)
                request_id = f"assistant-restore:{episode_id}"
                if episode["state"] in {"bound", "restored"}:
                    prior = conn.execute(
                        "SELECT receipt_json FROM v2_assistant_rebind_audit "
                        "WHERE request_id=? AND outcome='ok' ORDER BY audit_id LIMIT 1", (request_id,),
                    ).fetchone()
                    conn.commit()
                    return {"outcome": "duplicate", "duplicate": True, "episode": episode,
                            "receipt": json.loads(prior["receipt_json"]) if prior else {}}
                if episode["state"] != "spawned":
                    raise ValueError("assistant_restore_not_spawned")
                name = episode["name"]
                old = _binding_conn(conn, env_binding, name=name, include_target=False)
                stamp = _stamp()
                digest = hashlib.sha256(json.dumps(
                    {"episode_id": episode_id, "target": episode["stream_id"],
                     "generation": episode["last_generation"]},
                    sort_keys=True, separators=(",", ":")).encode()).hexdigest()

                def finish(state: str, reason: str | None, event: str, outcome: str,
                           new: dict[str, Any] | None, receipt: dict[str, Any],
                           grant_carry: str | None = None) -> dict[str, Any]:
                    conn.execute(
                        "UPDATE v2_assistant_restore_episode SET state=?,reason=?,grant_carry=?,updated_at=? "
                        "WHERE episode_id=?", (state, reason, grant_carry, stamp, episode_id),
                    )
                    conn.execute(
                        "INSERT INTO v2_assistant_restore_audit"
                        "(episode_id,attempt_seq,event,outcome,detail_json,request_id,created_at) "
                        "VALUES(?,?,?,?,?,NULL,?)",
                        (episode_id, int(episode["attempt_seq"]), event, outcome,
                         json.dumps({"old_binding": old, "new_binding": new,
                                     **({"grant_carry": grant_carry} if grant_carry else {})}), stamp),
                    )
                    updated = dict(conn.execute(
                        "SELECT * FROM v2_assistant_restore_episode WHERE episode_id=?", (episode_id,),
                    ).fetchone())
                    return {**receipt, "episode": updated}

                def rebind_audit(outcome: str, new: dict[str, Any] | None,
                                 receipt: dict[str, Any]) -> None:
                    conn.execute(
                        "INSERT INTO v2_assistant_rebind_audit(request_id,payload_digest,actor_stream_id,"
                        "actor_generation,old_binding_json,new_binding_json,outcome,receipt_json,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (request_id, digest, RESTORE_ACTOR, episode["generation"], json.dumps(old),
                         json.dumps(new) if new is not None else None, outcome, json.dumps(receipt), stamp),
                    )

                moved = (
                    old["stream_id"] != episode["stream_id"]
                    or old["generation"] != episode["generation"]
                    or int(old["revision"]) != int(episode["expected_revision"])
                )
                if moved:
                    receipt = {"error_code": "assistant_restore_superseded"}
                    rebind_audit("assistant_restore_superseded", None, receipt)
                    result = finish("superseded", "binding_moved", "superseded", "binding_moved",
                                    None, {"outcome": "superseded", "duplicate": False})
                    conn.commit()
                    return result
                target = _seat_conn(conn, episode["stream_id"])
                try:
                    _live_seat(target, target=True)
                    live = (
                        target["session_generation"] == episode["last_generation"]
                        and str(target["claude_session_id"] or "") == episode["claude_session_id"]
                    )
                except ValueError:
                    live = False
                if not live:
                    conn.rollback()
                    return {"outcome": "holder_lost", "duplicate": False, "episode": episode}
                new = {"stream_id": episode["stream_id"], "generation": episode["last_generation"],
                       "source": "durable", "revision": int(old["revision"]) + 1,
                       "effective_provider": target["provider"],
                       "effective_model": target["effective_model"],
                       "effective_effort": target["effective_effort"]}
                conn.execute(
                    "INSERT INTO v2_assistant_direct_binding(name,stream_id,generation,revision,updated_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                    "stream_id=excluded.stream_id,generation=excluded.generation,"
                    "revision=excluded.revision,updated_at=excluded.updated_at",
                    (name, new["stream_id"], new["generation"], new["revision"], stamp),
                )
                receipt = {"type": "assistant.rebind.ok", "request_id": request_id,
                           "old_binding": old, "new_binding": new, "duplicate": False}
                rebind_audit("ok", new, receipt)
                grant_carry = None
                if name == primary_assistant_name():
                    lifecycle_authority.binding_change(
                        conn, old=old, new=new, binding_revision=new["revision"], actor_kind="daemon",
                        actor_identity=RESTORE_ACTOR, actor_generation=episode["generation"],
                        reason=f"assistant restore episode {episode_id} ({episode['trigger']})",
                        request_id=request_id)
                    grant_carry = "binding_derived"
                result = finish("bound", None, "bound", "ok", new,
                                {"outcome": "ok", "duplicate": False, "receipt": receipt},
                                grant_carry=grant_carry)
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise
        async with self.front_desk_fence(), self.session_graph_lock:
            return await self.submit(_op)

    async def restore_reset_budget(
        self, *, episode_id: int, request_id: str, env_binding: dict[str, str],
    ) -> dict[str, Any]:
        """Operator retry of a degraded episode: a new budget epoch, same history."""
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                prior = conn.execute(
                    "SELECT detail_json FROM v2_assistant_restore_audit WHERE request_id=?", (request_id,),
                ).fetchone()
                if prior is not None:
                    conn.commit()
                    return {"duplicate": True, "detail": json.loads(prior["detail_json"] or "{}")}
                found = conn.execute(
                    "SELECT * FROM v2_assistant_restore_episode WHERE episode_id=?", (episode_id,),
                ).fetchone()
                episode = dict(found) if found else None
                binding = (_binding_conn(conn, env_binding, name=episode["name"], include_target=False)
                           if episode else None)
                if (episode is None or episode["state"] != "degraded"
                        or binding["stream_id"] != episode["stream_id"]
                        or binding["generation"] != episode["generation"]
                        or int(binding["revision"]) != int(episode["expected_revision"])):
                    conn.rollback()
                    return {"duplicate": False, "error_code": "assistant_restore_not_degraded"}
                stamp = _stamp()
                epoch = int(episode["budget_epoch"]) + 1
                conn.execute(
                    "UPDATE v2_assistant_restore_episode SET budget_epoch=?,budget_used=0,"
                    "trigger='manual',state='pending',reason=NULL,next_attempt_at=?,updated_at=? "
                    "WHERE episode_id=? AND state='degraded'", (epoch, stamp, stamp, episode_id),
                )
                detail = {"action": "retry", "episode_id": episode_id, "effect": "budget_reset",
                          "budget_epoch": epoch}
                conn.execute(
                    "INSERT INTO v2_assistant_restore_audit"
                    "(episode_id,attempt_seq,event,outcome,detail_json,request_id,created_at) "
                    "VALUES(?,?,'budget_reset','manual',?,?,?)",
                    (episode_id, int(episode["attempt_seq"]), json.dumps(detail), request_id, stamp),
                )
                conn.commit()
                return {"duplicate": False, "detail": detail}
            except BaseException:
                conn.rollback()
                raise
        return await self.submit(_op)

    async def fail_closed_assistant_routes(self, *, stream_id: str, target_stream_id: str,
                                           target_generation: str) -> int:
        from thread_home_route import exclude_open

        def _op(conn: sqlite3.Connection) -> int:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # A message its thread's lead still answers does not depend on the desk's seat.
                changed = conn.execute(
                    "UPDATE v2_assistant_composite_routes AS r SET delivery_state='failed',"
                    "error_code='assistant_target_closed',updated_at=? "
                    "WHERE stream_id=? AND route_target=? AND route_target_generation=? "
                    "AND routing_state='resolved' AND COALESCE(delivery_state,'')!='failed' "
                    "AND NOT EXISTS (SELECT 1 FROM v2_assistant_composite_publications p "
                    "WHERE p.stream_id=r.stream_id AND p.reply_to_message_id=r.input_identity "
                    "AND (p.publish_kind='result' OR json_extract(p.canonical_payload_json,'$.response_state')='final'))"
                    + exclude_open(conn),
                    (_stamp(), stream_id, target_stream_id, target_generation),
                ).rowcount
                if changed:
                    conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?, terminal_reason='route_failed',
                        lease_owner=NULL,lease_until=NULL WHERE terminal_at IS NULL AND delivered_at IS NULL
                        AND notice_id IN (SELECT 'thread_lead_return:' || dispatch_id
                            FROM v2_assistant_composite_routes WHERE stream_id=? AND route_target=?
                            AND route_target_generation=? AND delivery_state='failed')""",
                        (_stamp(), stream_id, target_stream_id, target_generation))
                target = _seat_conn(conn, target_stream_id)
                if (target and target["session_generation"] == target_generation
                        and target.get("close_kind") not in (None, "", "handed_off")):
                    changed += conn.execute(
                        "UPDATE v2_assistant_composite_routes SET routing_state='routing_failed',"
                        "delivery_state='failed',error_code='assistant_target_closed',updated_at=? "
                        "WHERE stream_id=? AND routing_state IN ('queued','classifying') AND dispatch_id IS NULL "
                        "AND json_extract(route_json,'$.direct_binding_origin.stream_id')=? "
                        "AND json_extract(route_json,'$.direct_binding_origin.generation')=?",
                        (_stamp(), stream_id, target_stream_id, target_generation),
                    ).rowcount
                conn.commit()
                return changed
            except BaseException:
                conn.rollback()
                raise
        return await self.submit(_op)
