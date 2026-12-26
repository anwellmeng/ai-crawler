"""The award library: what the app knows about each award site.

An *award* is a recipe (how to read the site) plus what a recipe doesn't say: a
display name, the editions (a year, a season) the user can collect, and where it
came from. It is one portable file, `<id>.award.json` (format version 1), so
that a later release can share awards by file.

Built-in awards come from `config.bundled_recipes_dir()`: `library.json` (the
manifest) and one recipe per award. The user's own awards live in
`DATA_DIR/awards/`. A local award with a built-in id replaces the built-in one.
Nothing here writes to that folder except `save_award`, which nothing calls yet.

Award files are untrusted input: they are validated strictly, and every
edition URL has to stay on the award's own site.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterator

from . import config, db
from .scrapers.recipe import Recipe, RecipeError, load_recipe, recipe_to_dict, var_values
from .utils import page_key, site

logger = logging.getLogger(__name__)

FORMAT = "author-crawler-award"
VERSION = 1
LIBRARY_VERSION = 1
LIBRARY_FILE = "library.json"
LOCAL_SUFFIX = ".award.json"
MAX_FILE_BYTES = 2_000_000
MAX_EDITIONS = 500          # a template with more combinations than this is refused, unexpanded
VERIFIED = ("sample",)
RESERVED_IDS = frozenset({"library"})
_ID = re.compile(r"[a-z0-9_]+")
_NAME_LENGTH = 200

ORIGIN_BUILT_IN = "built in"
ORIGIN_COPY = "local copy"
ORIGIN_YOURS = "yours"


class AwardError(ValueError):
    """An award file or manifest that can't be used. The text is fit to show."""


@dataclass(frozen=True)
class Edition:
    key: str
    label: str
    urls: tuple[str, ...]


@dataclass(frozen=True)
class Award:
    id: str
    name: str
    site: str
    recipe: Recipe                      # never has `discovery`
    editions: tuple[Edition, ...]       # as the user sees them (derived for a template)
    declared: tuple[Edition, ...] = ()  # the `editions` the file gives, as written
    based_on: str | None = None
    verified: str | None = None         # "sample": run on the live site; set by the library, not the file
    origin: str = ORIGIN_YOURS
    built_in_changed: bool = False

    @property
    def needs_start_pages(self) -> bool:
        """An award that reads its start pages from the user and has none yet."""
        return self.recipe.seeds.input and not self.editions

    def edition_urls(self, keys: list[str] | tuple[str, ...]) -> list[str]:
        """The start URLs of the chosen editions, in edition order, each page once."""
        wanted = set(keys)
        known = {e.key for e in self.editions}
        unknown = sorted(wanted - known)
        if unknown:
            raise AwardError(f"{self.name} has no edition {', '.join(repr(k) for k in unknown)}.")
        seen: set[str] = set()
        urls = []
        for edition in self.editions:
            if edition.key not in wanted:
                continue
            for url in edition.urls:
                key = page_key(url)
                if key not in seen:
                    seen.add(key)
                    urls.append(url)
        return urls


@dataclass(frozen=True)
class Library:
    awards: tuple[Award, ...]
    problems: tuple[dict, ...] = field(default_factory=tuple)   # {file, message}


# ── Validation helpers ────────────────────────────────────────────────────────

def _fail(where: str, message: str) -> AwardError:
    return AwardError(f"{where}: {message}" if where else message)


def _join(where: str, key: str) -> str:
    return f"{where}.{key}" if where else key


def _object(value: Any, where: str, allowed: set[str], required: set[str] = frozenset()) -> dict:
    if not isinstance(value, dict):
        raise _fail(where, "must be an object")
    for key in value:
        if key not in allowed:
            raise _fail(_join(where, str(key)), f"unknown key (allowed: {', '.join(sorted(allowed))})")
    for key in sorted(required):
        if key not in value:
            raise _fail(_join(where, key), "is required")
    return value


def _text(value: Any, where: str, limit: int = _NAME_LENGTH) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _fail(where, "must be a non-empty string")
    if len(value) > limit or any(ord(c) < 32 for c in value):
        raise _fail(where, f"must be one line of at most {limit} characters")
    return value


def _url(value: Any, where: str) -> str:
    text = _text(value, where, 2000)
    if not re.match(r"https?://[^/\s?#]+", text, re.IGNORECASE) or any(c.isspace() for c in text):
        raise _fail(where, f"must be an http(s) URL, got {text!r}")
    try:
        if not site(text):
            raise ValueError
    except ValueError:
        raise _fail(where, f"is not a usable web address: {text!r}") from None
    return text


def _on_site(url: str, award_site: str) -> bool:
    """The same host as the award's site, or under it (www. ignored)."""
    try:
        host, base = site(url), site(award_site)
    except ValueError:
        return False
    return bool(base) and (host == base or host.endswith("." + base))


def _parse_editions(data: Any, where: str) -> tuple[Edition, ...]:
    if not isinstance(data, list) or not data:
        raise _fail(where, "must be a non-empty list")
    if len(data) > MAX_EDITIONS:
        raise _fail(where, f"has more than {MAX_EDITIONS} editions")
    out = []
    for i, item in enumerate(data):
        here = f"{where}[{i}]"
        _object(item, here, {"key", "label", "urls"}, {"key", "label", "urls"})
        urls = item["urls"]
        if not isinstance(urls, list) or not urls:
            raise _fail(_join(here, "urls"), "must be a non-empty list of URLs")
        out.append(Edition(
            key=_text(item["key"], _join(here, "key"), 80),
            label=_text(item["label"], _join(here, "label"), 80),
            urls=tuple(_url(u, f"{here}.urls[{j}]") for j, u in enumerate(urls)),
        ))
    return tuple(out)


def _template_editions(recipe: Recipe) -> tuple[Edition, ...]:
    """One edition per combination of the template's variables, in `expand_seeds` order."""
    seeds = recipe.seeds
    count = 1   # counted before anything is expanded: a range of a billion must not be built
    for _, var in seeds.vars:
        count *= abs(var.range[1] - var.range[0]) + 1 if var.range else len(var.values or ())
    if count > MAX_EDITIONS:
        raise _fail("recipe.seeds", f"would make {count} editions; at most {MAX_EDITIONS} are allowed")
    # `year` varies slowest (newest first reads best); the other variables keep the recipe's order inside it.
    order = sorted(range(len(seeds.vars)), key=lambda i: seeds.vars[i][0] != "year")
    values = [var_values(seeds.vars[i][1]) for i in order]
    out = []
    for picked in itertools.product(*values):
        combo = [""] * len(order)
        for i, value in zip(order, picked):
            combo[i] = value
        url = seeds.template
        for (name, _), value in zip(seeds.vars, combo):
            url = url.replace("{" + name + "}", value)
        label = " ".join(combo)
        out.append(Edition(key="-".join(combo), label=label[:1].upper() + label[1:], urls=(url,)))
    return tuple(out)


def _derive_editions(recipe: Recipe, award_site: str, declared: tuple[Edition, ...] | None) -> tuple[Edition, ...]:
    """The editions the user sees, checked against the recipe's seeds and the award's site."""
    seeds = recipe.seeds
    if seeds.template is not None:
        if declared:
            raise _fail("editions", "not allowed here: this award's editions come from its recipe's template")
        editions = _template_editions(recipe)
    elif seeds.urls is not None:
        if declared:
            editions = declared
            given = [u for e in editions for u in e.urls]
            if len(set(given)) != len(given) or len({page_key(u) for u in given}) != len(given):
                raise _fail("editions", "a page is listed more than once")
            if set(given) != set(seeds.urls):
                raise _fail("editions", "their URLs must be exactly the recipe's seeds.urls")
        else:
            editions = (Edition("all", "All pages", tuple(seeds.urls)),)
    else:  # input: the user's own start pages
        editions = declared or ()
    keys = [e.key for e in editions]
    if len(set(keys)) != len(keys):
        raise _fail("editions", f"two editions have the same key ({next(k for k in keys if keys.count(k) > 1)!r})")
    for i, edition in enumerate(editions):
        for url in edition.urls:
            if not _on_site(url, award_site):
                raise _fail(f"editions[{i}]", f"{url} is not on the award's site ({site(award_site)})")
    return editions


def _load_recipe(data: Any) -> Recipe:
    if isinstance(data, dict) and "discovery" in data:
        raise _fail("recipe.discovery", "not allowed: an award carries the rule, not how it was found")
    try:
        return load_recipe(data)
    except RecipeError as exc:
        raise _fail("recipe", str(exc)) from exc


# ── The award file ────────────────────────────────────────────────────────────

def _parse_award(data: Any) -> Award:
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise AwardError("This is not an award file.")
    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise _fail("version", "must be 1")
    if version > VERSION:
        raise AwardError("This award was made by a newer version of the app.")
    _object(data, "", {"format", "version", "id", "name", "site", "editions", "based_on", "recipe"},
            {"id", "name", "site", "recipe"})
    award_id = data["id"]
    if not isinstance(award_id, str) or not _ID.fullmatch(award_id):
        raise _fail("id", f"may only contain a-z, 0-9 and '_', got {award_id!r}")
    award_site = _url(data["site"], "site")
    recipe = _load_recipe(data["recipe"])
    if not _on_site(recipe.site, award_site):
        raise _fail("recipe.site", f"{recipe.site} is not on the award's site ({site(award_site)})")
    declared = _parse_editions(data["editions"], "editions") if "editions" in data else ()
    based_on = data.get("based_on")
    if based_on is not None and (not isinstance(based_on, str) or not re.fullmatch(r"[0-9a-f]{64}", based_on)):
        raise _fail("based_on", "must be a sha256 fingerprint")
    return Award(
        id=award_id, name=_text(data["name"], "name"), site=award_site, recipe=recipe,
        editions=_derive_editions(recipe, award_site, declared), declared=declared, based_on=based_on,
    )


def load_award(source: str | Path | dict) -> Award:
    """Read and validate an award from a `.award.json` path or an already parsed dict."""
    if not isinstance(source, (str, Path)):
        return _parse_award(source)
    path = Path(source)
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise AwardError("The file is too big to be an award.")
        data = json.loads(path.read_text(encoding="utf-8"))
    except AwardError:
        raise
    except OSError as exc:
        raise AwardError(f"Cannot read the file ({exc.strerror or exc}).") from exc
    except (ValueError, RecursionError) as exc:   # UnicodeDecodeError is a ValueError
        raise AwardError(f"Not valid JSON ({exc}).") from exc
    return _parse_award(data)


def award_to_dict(award: Award) -> dict:
    """The file form of `award`. `load_award(award_to_dict(a))` gives an equal award (origin aside)."""
    recipe = recipe_to_dict(replace(award.recipe, discovery=None))
    out: dict[str, Any] = {"format": FORMAT, "version": VERSION, "id": award.id, "name": award.name,
                           "site": award.site}
    if award.declared:
        out["editions"] = [{"key": e.key, "label": e.label, "urls": list(e.urls)} for e in award.declared]
    if award.based_on:
        out["based_on"] = award.based_on
    out["recipe"] = recipe
    return out


def fingerprint(award: Award) -> str:
    """sha256 of the award's file form without `based_on`, keys sorted: what a local copy remembers."""
    data = award_to_dict(replace(award, based_on=None))
    text = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def save_award(award: Award, path: str | Path) -> None:
    """Write `award` as pretty JSON through a temp file and `os.replace`; parents are created."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".tmp")
    temp.write_text(json.dumps(award_to_dict(award), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temp, target)


# ── The library ───────────────────────────────────────────────────────────────

# The hosted app gives each request a throwaway folder (web/library.py).
_LOCAL: ContextVar[Path | None] = ContextVar("awards_folder", default=None)


def local_dir() -> Path:
    """The folder of the user's own awards: the one `using` named, else the app's."""
    return _LOCAL.get() or config.DATA_DIR / "awards"


@contextmanager
def using(folder: str | Path) -> Iterator[None]:
    """Everything in this context reads and writes local awards in `folder`."""
    token = _LOCAL.set(Path(folder))
    try:
        yield
    finally:
        _LOCAL.reset(token)


def _builtin_awards(directory: Path) -> list[Award]:
    """The built-in awards. A broken definition is a bug in the app, so this raises."""
    try:
        manifest = json.loads((directory / LIBRARY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AwardError(f"{LIBRARY_FILE}: cannot be read ({exc})") from exc
    _object(manifest, LIBRARY_FILE, {"version", "awards"}, {"version", "awards"})
    if manifest["version"] != LIBRARY_VERSION or isinstance(manifest["version"], bool):
        raise _fail(LIBRARY_FILE, f"version must be {LIBRARY_VERSION}")
    entries = manifest["awards"]
    if not isinstance(entries, dict):
        raise _fail(f"{LIBRARY_FILE}.awards", "must be an object")
    stems = sorted(p.stem for p in directory.glob("*.json") if p.name != LIBRARY_FILE)
    extra = sorted(set(entries) - set(stems))
    if extra:   # an entry without a recipe is a bug in the app
        raise _fail(LIBRARY_FILE, f"has entries with no recipe file: {extra}")
    unlisted = sorted(set(stems) - set(entries))   # e.g. a recipe `discover` just wrote: list it, don't fail
    if unlisted:
        logger.warning("recipes with no entry in %s, listed under their ids: %s", LIBRARY_FILE, unlisted)
    entries = {**entries, **{stem: {"name": stem} for stem in unlisted}}
    out = []
    for award_id, entry in entries.items():
        where = f"{LIBRARY_FILE}.awards.{award_id}"
        if not _ID.fullmatch(award_id):
            raise _fail(where, "the id may only contain a-z, 0-9 and '_'")
        _object(entry, where, {"name", "editions", "verified"}, {"name"})
        verified = entry.get("verified")
        if verified is not None and verified not in VERIFIED:
            raise _fail(_join(where, "verified"), f"must be one of {', '.join(VERIFIED)}")
        try:
            recipe = load_recipe(directory / f"{award_id}.json")
        except RecipeError as exc:
            raise _fail(where, str(exc)) from exc
        recipe = replace(recipe, discovery=None)
        declared = _parse_editions(entry["editions"], _join(where, "editions")) if "editions" in entry else ()
        if declared and recipe.seeds.urls is None:
            raise _fail(_join(where, "editions"), "only a recipe whose seeds are `urls` takes editions here")
        out.append(Award(
            id=award_id, name=_text(entry["name"], _join(where, "name")), site=recipe.site, recipe=recipe,
            editions=_derive_editions(recipe, recipe.site, declared), declared=declared,
            verified=verified, origin=ORIGIN_BUILT_IN,
        ))
    return out


def builtin_awards(bundled: Path | None = None) -> list[Award]:
    """The built-in awards (a broken definition raises, as for library())."""
    return _builtin_awards(bundled if bundled is not None else config.bundled_recipes_dir())


def local_awards(local: Path | None = None) -> dict[str, Award]:
    """The valid awards in the local folder by id (the first file by name wins); unusable files are left out."""
    folder = local if local is not None else local_dir()
    try:
        files = sorted(p for p in folder.iterdir() if p.is_file() and p.name.endswith(LOCAL_SUFFIX))
    except OSError:
        return {}
    out: dict[str, Award] = {}
    for path in files:
        try:
            award = load_award(path)
        except AwardError:
            continue
        out.setdefault(award.id, award)
    return out


def library(bundled: Path | None = None, local: Path | None = None) -> Library:
    """Built-in awards, then the user's. Reads only; a local file that can't be used is reported, not fatal."""
    builtin = _builtin_awards(bundled if bundled is not None else config.bundled_recipes_dir())
    by_id = {a.id: a for a in builtin}
    listed = list(builtin)
    problems: list[dict] = []
    folder = local if local is not None else local_dir()
    try:
        files = sorted(p for p in folder.iterdir() if p.is_file() and p.name.endswith(LOCAL_SUFFIX))
    except OSError:
        files = []
    seen_local: dict[str, str] = {}
    for path in files:
        try:
            award = load_award(path)
        except AwardError as exc:
            problems.append({"file": path.name, "message": str(exc)})
            continue
        if award.id in seen_local:
            problems.append({"file": path.name, "message": f"Has the same id as {seen_local[award.id]}."})
            continue
        seen_local[award.id] = path.name
        original = by_id.get(award.id)
        if original is None:
            listed.append(replace(award, origin=ORIGIN_YOURS))
            continue
        changed = award.based_on is not None and award.based_on != fingerprint(original)
        listed[listed.index(original)] = replace(award, origin=ORIGIN_COPY, built_in_changed=changed)
    return Library(tuple(listed), tuple(problems))


def history(award_ids: list[str] | tuple[str, ...]) -> dict[str, dict[str, dict]]:
    """{award_id: {edition_key: {collected_at, sites}}}: the latest complete, non-sample collection of
    each edition. Partial, failed, stopped, running and sample collections never count."""
    ids = list(dict.fromkeys(award_ids))
    out: dict[str, dict[str, dict]] = {}
    if not ids:
        return out
    marks = ",".join("?" * len(ids))
    with db.get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, award_id, edition_key, started_at, finished_at, sites FROM collections "
            f"WHERE state = 'complete' AND sample = 0 AND award_id IN ({marks}) "
            f"ORDER BY COALESCE(finished_at, started_at, ''), id", ids).fetchall()
        for row in rows:   # oldest first, so the last one of an edition wins
            sites = row["sites"]
            if sites is None:
                sites = conn.execute("SELECT COUNT(DISTINCT url) FROM collection_sites WHERE collection_id = ?",
                                     (row["id"],)).fetchone()[0]
            out.setdefault(row["award_id"], {})[row["edition_key"]] = {
                "collected_at": row["finished_at"] or row["started_at"], "sites": sites}
    return out


# ── Choosing editions, latest attempts, and what to review (PR 3.5) ───────────

MODES = ("all", "custom", "new")


def all_collected_message(award: Award) -> str:
    return f"Every edition of {award.name} has been collected. Choose editions to collect one again."


def select_editions(award: Award, mode: str, keys=None, history_of: dict | None = None) -> list[str]:
    """The edition keys to collect, in the award's order. "all": every edition; "custom": `keys` (an unknown key,
    or none, is an AwardError); "new": every edition with no complete, non-sample collection, so a partial,
    failed, stopped, sample-only or never-collected one is included. "new" may come out empty (the caller says
    all_collected_message). `history_of` is `history([award.id])`'s result; it is read when not given."""
    if mode not in MODES:
        raise AwardError(f"Unknown way of choosing editions: {mode!r}.")
    if award.needs_start_pages:
        raise AwardError(f"{award.name} needs its start pages first. Add them, then collect.")
    order = [e.key for e in award.editions]
    if mode == "all":
        return order
    if mode == "custom":
        wanted = list(dict.fromkeys(keys or ()))
        if not wanted:
            raise AwardError("Choose at least one edition.")
        unknown = [k for k in wanted if k not in order]
        if unknown:
            raise AwardError(f"{award.name} has no edition {', '.join(repr(k) for k in unknown)}.")
        return [k for k in order if k in wanted]
    done = (history_of if history_of is not None else history([award.id])).get(award.id, {})
    return [k for k in order if k not in done]


_FAILED_PAGES = re.compile(r"(\d+) pages? could not be read")


def attempts(award_ids: list[str] | tuple[str, ...]) -> dict[str, dict[str, dict]]:
    """{award_id: {edition_key: {id, state, date, sites, failed_pages, error}}}: the latest non-sample collection
    of each edition in any finished state (complete, partial, failed, stopped). Running collections and samples
    are left out: a sample never marks an edition complete and never shows as an attempt."""
    ids = list(dict.fromkeys(award_ids))
    out: dict[str, dict[str, dict]] = {}
    if not ids:
        return out
    marks = ",".join("?" * len(ids))
    with db.get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, award_id, edition_key, started_at, finished_at, state, sites, error FROM collections "
            f"WHERE sample = 0 AND state IN ('complete', 'partial', 'failed', 'stopped') AND award_id IN ({marks}) "
            f"ORDER BY id", ids).fetchall()
        for row in rows:   # oldest first, so the newest of an edition wins
            found = _FAILED_PAGES.search(row["error"] or "")
            out.setdefault(row["award_id"], {})[row["edition_key"]] = {
                "id": row["id"], "state": row["state"], "date": row["finished_at"] or row["started_at"],
                "sites": row["sites"] or 0, "failed_pages": int(found.group(1)) if found else 0, "error": row["error"]}
    return out


def complete_ids(award_ids) -> dict[str, dict[str, int]]:
    """{award_id: {edition_key: id}} of the newest complete, non-sample collection of each edition."""
    ids = list(dict.fromkeys(award_ids))
    out: dict[str, dict[str, int]] = {}
    if not ids:
        return out
    marks = ",".join("?" * len(ids))
    with db.get_conn() as conn:
        for row in conn.execute(
                f"SELECT id, award_id, edition_key FROM collections WHERE state = 'complete' AND sample = 0 "
                f"AND award_id IN ({marks}) ORDER BY id", ids):
            out.setdefault(row["award_id"], {})[row["edition_key"]] = row["id"]
    return out


def review_ids(award_id: str, edition_key: str) -> list[int]:
    """The collections to review for one edition: the newest complete one, if any, plus every partial one newer
    than it (every partial one when none is complete). A partial retry therefore adds to what was found before and
    never hides it. A failed collection has no sites and a stopped one is not used; samples never count."""
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT id, state FROM collections WHERE award_id = ? AND edition_key = ? AND sample = 0 "
            "AND state IN ('complete', 'partial') ORDER BY id", (award_id, edition_key)).fetchall()
    complete = [r["id"] for r in rows if r["state"] == "complete"]
    newest = complete[-1] if complete else 0
    return ([newest] if newest else []) + [r["id"] for r in rows if r["state"] == "partial" and r["id"] > newest]
