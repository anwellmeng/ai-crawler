"""Drop publisher links from the rows of a one-author-per-page award site.

Used by recipes with `extract.skip_publishers`, for sites whose "Website" field
is often the publisher's page. It is a heuristic on what the run already has
(author names, link URLs): no extra fetches, no network, no model. It cannot
prove that an author is self-published.

Pure functions; the engine supplies the pages' HTML and reports the drops.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

SHARED_SITE = "same site serves several authors"
SHOP_PAGE = "shop or catalog page"

_SHOP_SEGMENTS = frozenset({"product", "products", "shop", "store", "bookstore", "listing", "bookdetails", "p"})
_MIN_TOKEN = 4

# Words in an "author" field that publishers' domains are also made of: never enough on their own.
_GENERIC = frozenset("""
    author authors book books bookstore press kids with written created creator creative creations
    publishing publisher publishers publications little story stories storybook storybooks tales
    collective studio studios house media group company team family children childrens read reads
    reading readers learning education foundation institute world global online design designs
    works words games toys play series library illustrated illustrator
""".split())

# Degrees and titles. The second set are also surnames or names, so they only count after a comma.
_CREDENTIALS = frozenset("""
    phd md edd psyd mba mfa msw lcsw lmft lpc rn bsn msn dnp dds dvm jd esq med mph mps cpa
    dr mr mrs ms mx prof rev sir jr sr ii iii iv
""".split())
_CREDENTIALS_AFTER_COMMA = frozenset({"ma", "ba", "bs", "do", "ed", "pa", "np", "ot", "rd"})


def author_names(html: str, selector: str) -> list[str]:
    """The text of every element `selector` matches, empty ones left out."""
    soup = BeautifulSoup(html or "", "html.parser")
    texts = (" ".join(element.get_text(" ").split()) for element in soup.select(selector))
    return [text for text in texts if text]


def _ascii_lower(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def name_tokens(name: str) -> tuple[str, ...]:
    """The words of an author name, normalised, without degrees and titles."""
    tokens: list[str] = []
    for i, part in enumerate(_ascii_lower(name).replace("'", "").split(",")):
        for word in part.split():
            bare = word.replace(".", "")  # "Ph.D." -> "phd"
            if bare in _CREDENTIALS or (i and bare in _CREDENTIALS_AFTER_COMMA):
                continue
            tokens.extend(t for t in re.split(r"[^a-z0-9]+", word) if t)  # "J.K." -> "j", "k"
    return tuple(tokens)


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def name_in_host(url: str, names: Iterable[str]) -> bool:
    """True if an author name appears in the link's hostname (without its last label)."""
    host = re.sub(r"[^a-z0-9]", "", _ascii_lower(_host(url).rpartition(".")[0]))
    for name in names:
        tokens = name_tokens(name)
        candidates = [t for t in tokens if len(t) >= _MIN_TOKEN and t not in _GENERIC]
        full = [t for t in tokens if len(t) > 1]  # initials left out
        if len(full) > 1 and not {full[0], full[-1]} <= _GENERIC:
            candidates.append(full[0] + full[-1])
        if any(c in host for c in candidates):
            return True
    return False


def is_shop_page(url: str) -> bool:
    return any(part.lower() in _SHOP_SEGMENTS for part in urlsplit(url).path.split("/"))


def split_publisher_links(
    rows: list[tuple[str, str]], names_by_page: dict[str, list[str]]
) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
    """(kept rows, dropped (link, page, reason)) for a whole run's rows.

    `rows` are (link, source page) from every extract page, before de-duplication.
    In order: a name in the hostname keeps the link; a host linked from pages with
    two or more different sets of author names is dropped; so is a shop or catalog
    path; anything else is kept.
    """
    name_sets: dict[str, set[frozenset[tuple[str, ...]]]] = {}
    for link, page in rows:
        names = frozenset(t for t in map(name_tokens, names_by_page.get(page, ())) if t)
        if names:
            name_sets.setdefault(_host(link), set()).add(names)

    kept: list[tuple[str, str]] = []
    dropped: list[tuple[str, str, str]] = []
    for link, page in rows:
        if name_in_host(link, names_by_page.get(page, ())):
            kept.append((link, page))
        elif len(name_sets.get(_host(link), ())) >= 2:
            dropped.append((link, page, SHARED_SITE))
        elif is_shop_page(link):
            dropped.append((link, page, SHOP_PAGE))
        else:
            kept.append((link, page))
    return kept, dropped
