"""Sharing one award by file: what a shared file may hold, and how an imported one meets the library.

Export writes `awards.award_to_dict(award)` and nothing else (no history, cost, labels, dates or paths); one guard
refuses a definition that holds something private. Import is two steps: `read_award_file` + `compare` (nothing is
written), then `apply` after the user confirms, which checks the library again first and writes only
`awards.local_dir()/<id>.award.json` through `awards.save_award`.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

from . import awards, config
from .diagnostics import redact
from .scrapers.recipe import recipe_to_dict
from .utils import is_blocked_url, page_key

IMPORTED = " (imported)"
FIRST_LABELS = 10

NEW, SAME_BUILTIN, DIFFERS_BUILTIN, SAME_LOCAL, DIFFERS_LOCAL = (
    "new", "same_builtin", "differs_builtin", "same_local", "differs_local")
NOTHING_TO_IMPORT = (SAME_BUILTIN, SAME_LOCAL)
PRIVATE = ("This award can't be shared: its definition holds something private "
           "(an email address, a folder path or a key). Nothing was saved.")
CHANGED = "The library changed; preview the file again."


# ── Export ────────────────────────────────────────────────────────────────────

def export_text(award: awards.Award) -> str:
    """The shared file's text. Raises AwardError, writing nothing, if it holds anything private."""
    text = json.dumps(awards.award_to_dict(award), indent=2, ensure_ascii=False) + "\n"
    if redact(text) != text or "ANTHROPIC" in text or "sk-ant-" in text:
        raise awards.AwardError(PRIVATE)
    return text


# ── Import, step 1 ────────────────────────────────────────────────────────────

def read_award_file(path: Path) -> awards.Award:
    """The award in the file at `path`, checked as strictly as a local one, plus the import's own refusals.
    Errors name the file, never its folder."""
    name = path.name
    try:
        if path.stat().st_size > awards.MAX_FILE_BYTES:
            raise awards.AwardError("The file is too big to be an award.")
        award = check_award(parse_file(path.read_bytes()))
    except awards.AwardError as exc:
        raise awards.AwardError(f"{name}: {exc}") from None
    except OSError as exc:
        raise awards.AwardError(f"{name}: cannot read the file ({exc.strerror or exc}).") from None
    return award


def parse_file(raw: bytes):
    """What an award file says, not yet checked."""
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:    # a bad UTF-8 file is a ValueError too
        raise awards.AwardError(f"Not valid JSON ({exc}).") from None


def check_award(data) -> awards.Award:
    """The award `data` describes, with the import's own refusals."""
    if not isinstance(data, dict):     # a string would be taken by load_award as the path of another file
        raise awards.AwardError("Not an award file.")
    award = awards.load_award(data)
    if award.id in awards.RESERVED_IDS:
        raise awards.AwardError(f"'{award.id}' is reserved for the list of built-in awards.")
    if is_blocked_url(award.site):
        raise awards.AwardError("This site is a shop, a social network or a bookstore, not an award site.")
    return award


def _parts() -> tuple[dict[str, awards.Award], dict[str, awards.Award]]:
    """(built-in awards, valid local awards) by id."""
    builtin = {a.id: a for a in awards.builtin_awards()}
    return builtin, awards.local_awards()


def _signature(award_id: str) -> tuple:
    """What the library holds for `award_id` right now: the built-in's fingerprint and the local file's bytes."""
    builtin, _ = _parts()
    path = awards.local_dir() / f"{award_id}.award.json"
    try:
        local = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        local = None
    return (awards.fingerprint(builtin[award_id]) if award_id in builtin else None, local)


def compare(award: awards.Award) -> dict:
    """How `award` meets the library, by id. Writes nothing."""
    builtin, local = _parts()
    mine = local.get(award.id)
    if mine is None and (awards.local_dir() / f"{award.id}.award.json").exists():
        mine = False            # a file is there that can't be loaded: it would be overwritten, so say so
    same = awards.fingerprint(award)
    out = {"case": NEW, "choices": ["save"], "origin": awards.ORIGIN_YOURS, "message": "This award is new to the app."}
    if mine is None and award.id in builtin:
        if same == awards.fingerprint(builtin[award.id]):
            out.update(case=SAME_BUILTIN, choices=[], origin=awards.ORIGIN_BUILT_IN,
                       message="This award is already in the app as it is.")
        else:
            out.update(case=DIFFERS_BUILTIN, origin=awards.ORIGIN_COPY,
                       message="This differs from the built-in award of the same name. Adding it makes your own copy "
                               "that replaces the built-in one.")
    elif mine is not None:
        if mine and same == awards.fingerprint(mine):
            out.update(case=SAME_LOCAL, choices=[], origin=mine_origin(award.id, builtin),
                       message="This award is already in your library as it is.")
        else:
            out.update(case=DIFFERS_LOCAL, choices=["replace", "keep_both", "cancel"], origin=mine_origin(award.id, builtin),
                       message="You already have an award with this id, and it differs.")
            if mine:
                out["comparison"] = differences(award, mine)
    return out


def mine_origin(award_id: str, builtin: dict) -> str:
    return awards.ORIGIN_COPY if award_id in builtin else awards.ORIGIN_YOURS


def differences(file_award: awards.Award, mine: awards.Award) -> dict:
    theirs, here = {e.key for e in file_award.editions}, {e.key for e in mine.editions}
    return {
        "only_in_file": [e.label for e in file_award.editions if e.key not in here],
        "only_here": [e.label for e in mine.editions if e.key not in theirs],
        "in_both": [e.label for e in file_award.editions if e.key in here],
        "recipe_same": recipe_to_dict(replace(file_award.recipe, discovery=None)) == recipe_to_dict(replace(mine.recipe, discovery=None)),
        "name_same": file_award.name == mine.name,
        "start_pages_kept": bool(file_award.recipe.seeds.input),
    }


def describe(award: awards.Award, found: dict) -> dict:
    return {"id": award.id, "name": award.name, "site": award.site, "origin": found["origin"],
            "editions": len(award.editions), "first_labels": [e.label for e in award.editions[:FIRST_LABELS]],
            "input": bool(award.recipe.seeds.input)}


# ── Import, step 2 ────────────────────────────────────────────────────────────

def _imported_name(name: str) -> str:
    return name[: awards._NAME_LENGTH - len(IMPORTED)] + IMPORTED


def _unused_id(award_id: str, also_taken=()) -> str:
    builtin, local = _parts()
    taken = set(builtin) | set(local) | set(awards.RESERVED_IDS) | set(also_taken)
    n = 2
    while f"{award_id}_{n}" in taken or (awards.local_dir() / f"{award_id}_{n}.award.json").exists():
        n += 1
    return f"{award_id}_{n}"


def choice_error(case: str, choice: str) -> str | None:
    """Why `choice` doesn't fit what the preview offered, or None. Checked before the preview is used up."""
    if choice == "cancel":
        return None
    if case in NOTHING_TO_IMPORT:
        return "Nothing to import: this award is already in the app as it is."
    if case in (NEW, DIFFERS_BUILTIN):
        return None if choice == "save" else "Choose Add to library, or cancel."
    return None if choice in ("replace", "keep_both") else "Choose Replace mine, Keep both or Cancel."


def apply(award: awards.Award, case: str, choice: str, signature: tuple, also_taken=()) -> awards.Award:
    """Write what the user chose. Checks first that the library is as the preview saw it.
    `also_taken`: ids "keep both" mustn't use, beyond those the library holds."""
    if case in NOTHING_TO_IMPORT:
        raise awards.AwardError("Nothing to import: this award is already in the app as it is.")
    if _signature(award.id) != signature:
        raise awards.AwardError(CHANGED)
    out = result(award, case, choice, also_taken)
    out = awards.load_award(awards.award_to_dict(out))      # every check again, on what is about to be written
    awards.save_award(out, awards.local_dir() / f"{out.id}.award.json")
    return out


def result(award: awards.Award, case: str, choice: str, also_taken=()) -> awards.Award:
    """What `apply` would write for this choice; writes nothing."""
    builtin, local = _parts()
    current_builtin = awards.fingerprint(builtin[award.id]) if award.id in builtin else None
    based_on = award.based_on or current_builtin
    if case in (NEW, DIFFERS_BUILTIN):
        if choice != "save":
            raise awards.AwardError("Choose Add to library, or cancel.")
        out = replace(award, based_on=based_on if award.id in builtin else award.based_on)
    elif choice == "replace":
        mine = local.get(award.id)
        declared = award.declared
        if award.recipe.seeds.input and mine is not None:
            # An input award's editions are the user's start pages: keep theirs, add the file's (matched by page).
            have = {page_key(u) for e in mine.declared for u in e.urls}
            declared = tuple(mine.declared) + tuple(e for e in award.declared if not any(page_key(u) in have for u in e.urls))
        out = replace(award, declared=declared, based_on=based_on if award.id in builtin else award.based_on)
    elif choice == "keep_both":
        out = replace(award, id=_unused_id(award.id, also_taken), name=_imported_name(award.name), based_on=None)
    else:
        raise awards.AwardError("Choose Replace mine, Keep both or Cancel.")
    return out
