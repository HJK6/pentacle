"""Optional presentation preferences for full phone logins. Never grants access."""
from __future__ import annotations

import json
import os
import re

from retention import history_query


def settings():
    raw = os.environ.get("PENTACLE_HOME_PROFILES")
    if not raw:
        return None
    try:
        config = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(config, dict):
        return None
    logins = config.get("logins")
    if not isinstance(logins, dict) or not logins or not all(
        key and isinstance(name, str) and re.fullmatch(r"[\w][\w.-]{0,39}", name)
        for key, name in logins.items()
    ) or config.get("primary") not in logins.values():
        return None
    return config


def sender(principal):
    config = settings()
    if config and isinstance(principal, str) and principal.startswith("operator:"):
        return config["logins"].get(principal.removeprefix("operator:"))
    return None


def valid_boards(ids):
    return (isinstance(ids, list) and len(ids) <= 256
            and all(isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", key) for key in ids))


def _boards(conn, name):
    row = conn.execute("SELECT v FROM kv WHERE k=?", ("home.hidden_boards:" + name,)).fetchone()
    return json.loads(row[0]) if row else {"hidden_boards": []}


async def home_profile(ledger, admit):
    """The verified login selects the view. The caller cannot select a name."""
    if not admit or not sender(admit()):
        return None

    def read(conn):
        name = sender(admit())
        if not name:
            return None
        first = conn.execute("SELECT v FROM kv WHERE k=?", ("home.started:" + name,)).fetchone()
        return {"name": name, "primary": name == settings()["primary"], **_boards(conn, name),
                **({"first_seq": int(first[0])} if first else {})}

    # A change broadcast before hello finishes would miss this subscriber.
    # Order the snapshot read with the desk changes on the same writer.
    return await ledger.write(read)


async def home_dashboard_visibility(ledger, auth, person, hidden=...):
    """Check the durable desk binding and store the selection in the same transaction."""
    from store_lifecycle_authority import front_desk_principal

    store = ledger.store
    if (not store or auth.get("token_verified") is not True or not auth.get("session_generation")
            or any(auth.get(k) for k in ("service_authenticated", "dot_principal", "scoped_principal", "scope"))):
        raise PermissionError

    def update(conn):
        with conn:
            if hidden is not ...:
                conn.execute("BEGIN IMMEDIATE")
            bound = front_desk_principal(conn, store.lifecycle_front_desk) or {}
            if ((bound.get("stream_id"), bound.get("session_generation"))
                    != (auth.get("stream_id"), auth.get("session_generation"))):
                raise PermissionError
            config = settings()
            if not config or person not in config["logins"].values():
                raise ValueError("home_person_invalid")
            if hidden is not ...:
                if not valid_boards(hidden):
                    raise ValueError("home_boards_invalid")
                value = {"hidden_boards": sorted(set(hidden)),
                         "boards_revision": _boards(conn, person).get("boards_revision", 0) + 1}
                conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)",
                             ("home.hidden_boards:" + person, json.dumps(value)))
            return _boards(conn, person)

    # Both the read and the change run under the seat actor lock. Keep the read
    # in writer order so it observes the latest desk binding and dashboard update.
    return await ledger.write(update)


def source_sender(conn, route):
    """Use the original event, including retained thread inputs, never today's mapping."""
    from thread_tags import bound_event
    row = bound_event(conn, route["event_id"])
    if not row or row["stream_id"] != route["stream_id"]:
        raise ValueError("home_source_unavailable")
    event = json.loads(row["event_json"])
    if event.get("kind") != "USER" or event.get("message_id") != route["input_identity"]:
        raise ValueError("home_source_unavailable")
    return (event.get("raw") or {}).get("home_sender")


def recipients(conn, stream, identities):
    config = settings()
    if not config:
        return []
    people = set()
    for key in set(identities):
        route = history_query(conn, """SELECT stream_id,input_identity,event_id
            FROM v2_assistant_composite_routes WHERE stream_id=? AND input_identity=?""",
                              (stream, key)).fetchone()
        if not route:
            raise ValueError("home_source_unavailable")
        people.add(source_sender(conn, route) or config["primary"])
    return sorted(people)


def explicit(people):
    config = settings()
    if (not config or not isinstance(people, list) or not people or len(people) > 32
            or not all(name in config["logins"].values() for name in people)):
        raise ValueError("home_people_invalid")
    return sorted(set(people))


def started(conn, people):
    """A proactive post cannot create a secondary person's pre-conversation history."""
    primary = settings()["primary"]
    return [name for name in people if name == primary or conn.execute(
        "SELECT 1 FROM kv WHERE k=?", ("home.started:" + name,)).fetchone()]
