"""Sharing the shared awards: importing a file, saving one, an award's history,
bringing a version back and taking an award out.

Every change is a new version in app.award_versions, made from the version the
person saw, in one transaction with the check that led to it; nothing is
overwritten or deleted. The rules for files are sharing's and awards', run
inside library.opened(). An imported file is a stranger's: nothing about it is
kept between the two steps, and nothing about it is logged.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import replace
from uuid import UUID

from .. import awards, sharing
from ..scrapers.recipe import recipe_to_dict
from . import collecting, library
from .common import NotFound, Unprocessable

VERSIONS_SHOWN = 50
MAX_ID = 80                    # the table's
_TEXT = 4_000                  # characters in one text of a file
_RUN = 500                     # characters that could be one address; the private-data check is slow on more
_MESSAGE = 300
_NEWER = "This award file is in a newer format than can be read here."
_NOT_AWARD = "This is not an award file."
_ALREADY = "This is already how the award is."


class Moved(library.Conflict):
    """The library isn't as the preview saw it; `preview` is how it is now."""

    def __init__(self, preview: dict) -> None:
        super().__init__("The library has changed since you looked. Nothing was saved. Check the file again.")
        self.preview = preview


# ── Reading a file ────────────────────────────────────────────────────────────

def _check_values(data) -> None:
    """Refuse what the database can't hold, anywhere in the file, before anything reads it."""
    left = [data]
    while left:  # no recursion: the file decides how deep it goes
        value = left.pop()
        if isinstance(value, dict):
            left.extend(value)
            left.extend(value.values())
        elif isinstance(value, list):
            left.extend(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise awards.AwardError("It holds a number that isn't finite.")
        elif isinstance(value, str):
            if "\x00" in value or any("\ud800" <= c <= "\udfff" for c in value):
                raise awards.AwardError("It holds a character that can't be kept.")
            if len(value) > _TEXT or max(map(len, re.split(r"[^A-Za-z0-9._%+\-]+", value))) > _RUN:
                raise awards.AwardError("It holds a text that is too long.")


def _read(data: bytes, name: str) -> awards.Award:
    """The award in an uploaded file, with every check; Unprocessable names the file."""
    try:
        if len(data) > awards.MAX_FILE_BYTES:
            raise awards.AwardError("The file is too big to be an award.")
        try:
            raw = sharing.parse_file(data)
        except awards.AwardError:  # the parser's own words mean nothing to a person
            raise awards.AwardError(_NOT_AWARD) from None
        _check_values(raw)
        # A recipe given as text would be read as the path of a file on this server.
        if isinstance(raw, dict) and "recipe" in raw and not isinstance(raw["recipe"], dict):
            raise awards.AwardError("recipe: must be an object")
        newer = isinstance(raw, dict) and raw.get("format") == awards.FORMAT and \
            isinstance(raw.get("version"), int) and raw["version"] > awards.VERSION
        if newer:
            raise awards.AwardError(_NEWER)
        award = sharing.check_award(raw)
        if len(award.id) > MAX_ID:
            raise awards.AwardError(f"Its id is longer than {MAX_ID} characters.")
        _shareable(award)
    except awards.AwardError as exc:
        message = str(exc)
        if message == sharing.PRIVATE:
            message = ("This award can't be imported: its definition holds something private "
                       "(an email address, a folder path or a key).")
        raise _refused(name, message) from None
    except Exception:  # a stranger's file: whatever it trips over, it is the file that is wrong
        raise _refused(name, _NOT_AWARD) from None
    return award


def _refused(name: str, message: str) -> Unprocessable:
    if len(message) > _MESSAGE:
        message = message[:_MESSAGE - 1] + "\u2026"
    return Unprocessable(f"{name}: {message}".encode("utf-8", "replace").decode("utf-8"))


def _shareable(award: awards.Award) -> None:
    sharing.export_text(award)
    library.fits(award)


# ── Importing ─────────────────────────────────────────────────────────────────

def _same_setup(a: awards.Award, b: awards.Award) -> bool:
    """Equal in everything but id and name."""
    return awards.fingerprint(replace(a, id=b.id, name=b.name)) == awards.fingerprint(b)


def _reading(award: awards.Award) -> dict:
    """How the award's site is read: the recipe without what its editions already
    say (their addresses, a template's values), its name or its pace."""
    recipe = recipe_to_dict(replace(award.recipe, discovery=None))
    for key in ("name", "concurrency", "delay"):
        recipe.pop(key, None)
    seeds = recipe["seeds"]
    if "urls" in seeds:
        seeds["urls"] = None
    for var in seeds.get("vars", {}).values():
        var.pop("range", None)
        var.pop("values", None)
    return recipe


def _last(conn, award_id: str) -> dict | None:
    row = conn.execute(f"SELECT {library.CHANGED_BY} FROM app.award_versions WHERE award_id = %s "
                       "ORDER BY version DESC LIMIT 1", (award_id,)).fetchone()
    return None if row is None else library.changed_by(row)


def _preview(conn, current: library.Opened, award: awards.Award, data: bytes) -> dict:
    """How the file meets the library as `current` has it. Writes nothing."""
    found = sharing.compare(award)
    case, comparison = found["case"], found.get("comparison")
    builtin = {a.id: a for a in awards.builtin_awards()}.get(award.id)
    mine = awards.local_awards().get(award.id)
    if case == sharing.DIFFERS_BUILTIN:
        comparison = sharing.differences(award, builtin)
    # An input award keeps its winners pages, so replacing may change nothing.
    if case == sharing.DIFFERS_LOCAL and mine is not None and \
            awards.fingerprint(sharing.result(award, case, "replace")) == awards.fingerprint(mine):
        case, comparison = sharing.SAME_LOCAL, None
    if comparison is not None:  # sharing's compares the addresses too, which the editions already show
        other = builtin if case == sharing.DIFFERS_BUILTIN else mine
        comparison["recipe_same"] = _reading(award) == _reading(other)
    copy = None
    if case not in sharing.NOTHING_TO_IMPORT:
        copy = next(({"id": a.id, "name": a.name} for a in current.library.awards
                     if a.id != award.id and _same_setup(a, award)), None)
    if case in sharing.NOTHING_TO_IMPORT:
        choices = []
    elif case == sharing.DIFFERS_LOCAL:
        choices = ["replace"] if copy else ["replace", "keep_both"]
    else:
        choices = ["save"]
    described = sharing.describe(award, found)
    del described["origin"]
    seen = [hashlib.sha256(data).hexdigest(), case, current.version(award.id),
            builtin and awards.fingerprint(builtin), copy and copy["id"]]
    return {"award": described, "case": case, "choices": choices,
            "stamp": hashlib.sha256(json.dumps(seen).encode()).hexdigest(),
            "version": current.version(award.id),
            "removed": _last(conn, award.id) if award.id in current.removed else None,
            "last_change": _last(conn, award.id) if case == sharing.DIFFERS_LOCAL else None,
            "comparison": comparison, "copy": copy}


def preview(store, user_id: UUID, data: bytes, name: str) -> dict:
    award = _read(data, name)
    with store.as_user(user_id) as conn, library.opened(conn) as current:
        return _preview(conn, current, award, data)


def bring_in(store, user_id: UUID, data: bytes, name: str, choice: str, stamp: str | None) -> dict:
    """Do what was chosen about this file, if the library is still as the
    preview with `stamp` saw it; the award as it is listed afterwards."""
    award = _read(data, name)
    try:
        with store.as_user(user_id) as conn:
            with library.opened(conn) as current:
                shown = _preview(conn, current, award, data)
                if stamp != shown["stamp"]:
                    raise Moved(shown)
                if choice not in shown["choices"]:
                    raise Unprocessable("That can't be done with this file. Nothing was saved.")
                try:
                    saved = sharing.apply(award, shown["case"], choice, sharing._signature(award.id),
                                          also_taken=current.versions)
                    if len(saved.id) > MAX_ID:
                        raise awards.AwardError("Its id is too long for a second copy.")
                    library.save(conn, current, saved, "imported")
                except awards.AwardError as exc:
                    raise _refused(name, str(exc)) from None
            return collecting.view(conn, saved.id)
    except library.Changed:  # somebody was faster, between the look and the write
        raise Moved(preview(store, user_id, data, name)) from None


# ── Saving a file ─────────────────────────────────────────────────────────────

def file_text(store, user_id: UUID, award_id: str) -> str:
    with store.as_user(user_id) as conn, library.opened(conn) as current:
        award = next((a for a in current.library.awards if a.id == award_id), None)
        if award is None:
            raise NotFound("no such award")
        try:
            return sharing.export_text(award)
        except awards.AwardError as exc:
            raise Unprocessable(str(exc)) from None


# ── History ───────────────────────────────────────────────────────────────────

def _built_in(award_id: str) -> awards.Award | None:
    return next((a for a in awards.builtin_awards() if a.id == award_id), None)


def _loaded(definition) -> awards.Award | None:
    if definition is None:
        return None
    try:
        return awards.load_award(definition)
    except Exception:  # an older format, say: shown, but it can't be brought back
        return None


def versions(store, user_id: UUID, award_id: str) -> dict:
    builtin = _built_in(award_id)
    with store.as_user(user_id) as conn:
        rows = conn.execute(f"SELECT version, change, removed, definition, {library.CHANGED_BY} "
                            "FROM app.award_versions WHERE award_id = %s ORDER BY version DESC LIMIT %s",
                            (award_id, VERSIONS_SHOWN)).fetchall()
    if builtin is None and not rows:
        raise NotFound("no such award")
    newest = rows[0]["version"] if rows else 0
    out, name = [], award_id
    for row in reversed(rows):  # oldest first: a removal is named after what it removed
        award = _loaded(row["definition"])
        if row["definition"] is not None:
            name = library.words(row["definition"], "name", award_id)
        elif builtin is not None:
            name = builtin.name
        out.append({"version": row["version"], "change": row["change"], **library.changed_by(row),
                    "removed": row["removed"], "name": name,
                    "editions": None if award is None else len(award.editions),
                    "current": row["version"] == newest, "usable": award is not None})
    return {"id": award_id, "version": newest, "built_in": builtin is not None, "versions": out[::-1]}


def _seen(current: library.Opened, award_id: str, version: int) -> None:
    """The award must be one, and still at the version the person saw."""
    if not current.version(award_id) and _built_in(award_id) is None:
        raise NotFound("no such award")
    if version != current.version(award_id):
        raise library.Changed(award_id)


def restore(store, user_id: UUID, award_id: str, version: int, to: int) -> dict:
    """Version `to` as a new version, or with 0 the built-in award again."""
    with store.as_user(user_id) as conn:
        with library.opened(conn) as current:
            _seen(current, award_id, version)
            builtin = _built_in(award_id)
            shared = conn.execute("SELECT definition IS NOT NULL AS has FROM app.award_versions "
                                  "WHERE award_id = %s ORDER BY version DESC LIMIT 1", (award_id,)).fetchone()
            if to == 0:
                if builtin is None:
                    raise Unprocessable("This award has no built-in version.")
                if shared is None or not shared["has"]:
                    raise Unprocessable(_ALREADY)
                library.withdraw(conn, current, award_id, "restored")
            else:
                row = conn.execute("SELECT definition FROM app.award_versions WHERE award_id = %s "
                                   "AND version = %s", (award_id, to)).fetchone()
                award = None if row is None else _loaded(row["definition"])
                if award is None:
                    raise Unprocessable("That version can't be brought back.")
                now = next((a for a in current.library.awards if a.id == award_id), None)
                if now is not None and awards.fingerprint(now) == awards.fingerprint(award):
                    raise Unprocessable(_ALREADY)
                try:
                    library.save(conn, current, award, "restored")
                except awards.AwardError as exc:
                    raise Unprocessable(str(exc)) from None
        return collecting.view(conn, award_id)


def remove(store, user_id: UUID, award_id: str, version: int) -> dict:
    """Take an added award out of the library; its entry among the removed ones."""
    with store.as_user(user_id) as conn:
        with library.opened(conn) as current:
            _seen(current, award_id, version)
            if _built_in(award_id) is not None:
                raise Unprocessable("A built-in award can't be removed.")
            if award_id in current.removed:
                raise library.Changed(award_id)
            library.withdraw(conn, current, award_id, "removed")
        return library.removed(conn, [award_id])[0]
