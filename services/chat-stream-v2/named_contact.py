"""Read a single named SMS destination from local macOS communication databases."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from unicodedata import normalize


class DirectoryUnavailable(RuntimeError):
    """A required local store could not be read."""


class Unresolved(ValueError):
    """Local metadata could not establish exactly one person and number."""


def clean_name(text):
    if not isinstance(text, str) or len(text) > 80:
        raise Unresolved("recipient unclear")
    words = normalize("NFC", text).split()
    if not words or any(not all(c.isalpha() or c in "-'’." for c in word) for word in words):
        raise Unresolved("recipient unclear")
    return " ".join(words)


def destination(text, country=None):
    if not isinstance(text, str) or not re.fullmatch(r"\s*\+?[\d ()\u00a0.-]{7,30}\s*", text, re.ASCII):
        raise Unresolved("destination unclear")
    digits = re.sub(r"[^0-9]", "", text)
    if not text.strip().startswith("+"):
        if country and str(country).upper() not in {"US", "CA", "1", "+1"}:
            raise Unresolved("country code unclear")
        if len(digits) == 10:
            digits = "1" + digits
        elif len(digits) != 11 or not digits.startswith("1"):
            raise Unresolved("country code unclear")
    if not re.fullmatch(r"[1-9][0-9]{7,14}", digits):
        raise Unresolved("destination unclear")
    return "+" + digits


def read_only(file):
    return closing(sqlite3.connect(file.absolute().as_uri() + "?mode=ro", uri=True, timeout=1))


def binding(dispatch, query, name, phone):
    values = [dispatch, clean_name(query).casefold(), clean_name(name), phone]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def resolve(query, *, library=None):
    """Accept exact contact names or established, one-to-one iMessage chat metadata.

    Never use SMS bodies, group titles, or a recency ranking to break ties.
    """
    query = clean_name(query)
    library = library or Path.home() / "Library"
    book = library / "Application Support/AddressBook"
    people = {}

    def record(name, raw, country=None):
        name = clean_name(name)
        if query.casefold() not in {name.casefold(), name.split()[0].casefold()}:
            return
        key = name.casefold()
        _, numbers = people.setdefault(key, (name, set()))
        if raw:
            numbers.add(destination(raw, country))

    try:
        book_files = [*book.glob("AddressBook-v22.abcddb"), *book.glob("Sources/*/AddressBook-v22.abcddb")]
        messages = library / "Messages/chat.db"
        if not book_files and not messages.is_file():
            raise DirectoryUnavailable("directory sources unavailable")
        for path in book_files:
            with read_only(path) as con:
                # Pin each store's read view and retrieve names even for cards
                # with no phone, which can still make a first-name match ambiguous.
                rows = con.execute("""SELECT r.ZFIRSTNAME, r.ZLASTNAME, p.ZFULLNUMBER, p.ZCOUNTRYCODE, p.ZEXTENSION
                    FROM ZABCDRECORD r LEFT JOIN ZABCDPHONENUMBER p ON r.Z_PK=p.ZOWNER
                    WHERE trim(r.ZFIRSTNAME) = ? COLLATE NOCASE""", (query.split()[0],))
                for first, last, phone, country, extension in rows:
                    name = " ".join(x.strip() for x in (first, last) if x and x.strip())
                    if query.casefold() in {name.casefold(), first.strip().casefold()}:
                        if extension:
                            raise Unresolved("extension cannot receive SMS")
                        record(name, phone, country)
        if messages.exists():
            with read_only(messages) as con:
                rows = con.execute("""SELECT c.display_name,h.id,h.country FROM chat c
                    JOIN chat_handle_join j ON j.chat_id=c.ROWID JOIN handle h ON h.ROWID=j.handle_id
                    WHERE (trim(c.display_name)=? COLLATE NOCASE OR
                           substr(trim(c.display_name),1,instr(trim(c.display_name)||' ',' ')-1)=? COLLATE NOCASE)
                    AND c.style=45 AND coalesce(c.room_name,'')=''
                    AND coalesce(c.is_filtered,0)=0 AND coalesce(c.is_blackholed,0)=0
                    AND h.service='iMessage' AND h.id=c.chat_identifier
                    AND (SELECT count(*) FROM chat_handle_join WHERE chat_id=c.ROWID)=1
                    AND EXISTS (SELECT 1 FROM chat_message_join m JOIN message s ON s.ROWID=m.message_id
                                WHERE m.chat_id=c.ROWID AND s.is_from_me=1)
                    AND EXISTS (SELECT 1 FROM chat_message_join m JOIN message s ON s.ROWID=m.message_id
                                WHERE m.chat_id=c.ROWID AND s.is_from_me=0 AND s.handle_id=h.ROWID)""", (query, query))
                for title, phone, country in rows:
                    record(title, None if "@" in phone else phone, country)
    except (sqlite3.Error, OSError) as exc:
        raise DirectoryUnavailable("directory unavailable") from exc
    if len(people) != 1:
        raise Unresolved("recipient unclear")
    name, numbers = next(iter(people.values()))
    if len(numbers) != 1:
        raise Unresolved("destination unclear")
    return name, next(iter(numbers))
