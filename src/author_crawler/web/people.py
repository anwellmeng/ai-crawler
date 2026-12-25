"""Who may sign in: at most three people, managed from a terminal with the database
owner's connection. The web service can't change this list.

    MIGRATE_DATABASE_URL=... python3 -m author_crawler.web.people list|add|deactivate|activate|unbind

`add` asks for the address and name, so neither lands in the shell history.
`unbind` lets an address be taken up by another Google account.
"""

from __future__ import annotations

import os
import sys
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

MAX_ACTIVE = 3
_LOCK = 781202  # the same as the trigger's (migrations/0002)
_JOBS_LOCK = 781203  # web/jobs.py's


class PeopleError(RuntimeError):
    """Something that can't be done, in words for the terminal."""


def people(conn: psycopg.Connection) -> list[dict]:
    """Everyone, oldest first."""
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SELECT id, email, name, active, key_slot, google_sub IS NOT NULL AS bound, "
                       "last_login_at FROM app.users ORDER BY created_at, email")
        return cursor.fetchall()


def _free_slot(conn: psycopg.Connection) -> int:
    """The first secret nobody has, under the lock that makes changes take turns."""
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
    rows = people(conn)
    active = sum(p["active"] for p in rows)
    taken = {p["key_slot"] for p in rows}
    free = [slot for slot in range(1, MAX_ACTIVE + 1) if slot not in taken]
    if active >= MAX_ACTIVE or not free:
        raise PeopleError(f"{MAX_ACTIVE} people can already sign in. Deactivate one first.")
    return free[0]


def add_person(conn: psycopg.Connection, email: str, name: str) -> dict:
    """{"id", "key_slot"} of the new person."""
    email, name = email.strip().lower(), name.strip()
    local, at, domain = email.partition("@")
    if not (local and at and "." in domain) or any(c.isspace() for c in email) or "@" in domain:
        raise PeopleError("That isn't an email address.")
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
        if any(p["email"] == email for p in people(conn)):
            raise PeopleError("That address is already on the list (use activate if it was deactivated).")
        slot = _free_slot(conn)
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute("INSERT INTO app.users (email, name, key_slot) VALUES (%s, %s, %s) "
                           "RETURNING id, key_slot", (email, name or None, slot))
            return cursor.fetchone()


def _person(conn: psycopg.Connection, user_id: UUID) -> dict:
    for person in people(conn):
        if person["id"] == user_id:
            return person
    raise PeopleError("No such person.")


def _wait_for_jobs(conn: psycopg.Connection) -> None:
    """Before touching a person's row, always and before _LOCK. A job's transaction
    holds this lock and needs that row for its foreign keys, and deactivating
    takes this lock in a trigger: the other order can deadlock."""
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (_JOBS_LOCK,))


def set_active(conn: psycopg.Connection, user_id: UUID, active: bool) -> int | None:
    """Deactivating signs them out at once. Returns the key slot given up or given."""
    with conn.transaction():
        _wait_for_jobs(conn)
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
        person = _person(conn, user_id)
        if not active:
            conn.execute("UPDATE app.users SET active = false WHERE id = %s", (user_id,))
            return person["key_slot"]
        if person["active"] and person["key_slot"]:
            return person["key_slot"]
        # An active person without a slot doesn't count against themselves.
        conn.execute("UPDATE app.users SET active = false WHERE id = %s", (user_id,))
        slot = _free_slot(conn)
        conn.execute("UPDATE app.users SET active = true, key_slot = %s WHERE id = %s", (slot, user_id))
        return slot


def unbind(conn: psycopg.Connection, user_id: UUID) -> None:
    """Forget which Google account they signed in with, and sign them out."""
    with conn.transaction():
        _wait_for_jobs(conn)
        _person(conn, user_id)
        conn.execute("UPDATE app.users SET google_sub = NULL WHERE id = %s", (user_id,))
        conn.execute("DELETE FROM app.sessions WHERE owner_id = %s", (user_id,))


def _show(rows: list[dict]) -> None:
    if not rows:
        print("Nobody yet.")
    for number, person in enumerate(rows, 1):
        state = "active" if person["active"] else "deactivated"
        slot = f"key {person['key_slot']}" if person["key_slot"] else "no key slot"
        signed = "signed in before" if person["bound"] else "not signed in yet"
        print(f"{number}. {person['name'] or '(no name)'} <{person['email']}>: {state}, {slot}, {signed}")


def _choose(conn: psycopg.Connection) -> dict:
    rows = people(conn)
    _show(rows)
    answer = input("Number: ").strip()
    if not answer.isdigit() or not 1 <= int(answer) <= len(rows):
        raise PeopleError("Nothing chosen.")
    return rows[int(answer) - 1]


def _do(conn: psycopg.Connection, command: str) -> None:
    if command == "list":
        _show(people(conn))
    elif command == "add":
        made = add_person(conn, input("Google account address: "), input("Name: "))
        print(f"Added, with key slot {made['key_slot']}.")
    elif command == "unbind":
        unbind(conn, _choose(conn)["id"])
        print("Unbound and signed out.")
    else:
        slot = set_active(conn, _choose(conn)["id"], command == "activate")
        if command == "activate":
            print(f"Activated, with key slot {slot}.")
        else:
            print("Deactivated and signed out.")
            if slot:
                print(f"Their key is still in Secret Manager: destroy the versions of claude-key-{slot}.")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    commands = ("list", "add", "deactivate", "activate", "unbind")
    if len(argv) != 1 or argv[0] not in commands:
        print(f"Usage: python3 -m author_crawler.web.people {'|'.join(commands)}", file=sys.stderr)
        return 2
    url = os.environ.get("MIGRATE_DATABASE_URL", "").strip()
    if not url:
        print("Error: MIGRATE_DATABASE_URL must be set.", file=sys.stderr)
        return 2
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=15, prepare_threshold=None)
    except psycopg.Error as exc:  # its message can quote the URL
        print(f"Error: could not connect to the database ({type(exc).__name__}).", file=sys.stderr)
        return 1
    try:
        with conn:
            _do(conn, argv[0])
    except (PeopleError, psycopg.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
