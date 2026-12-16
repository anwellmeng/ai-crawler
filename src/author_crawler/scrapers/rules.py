"""Link-selection rules: which anchors on an HTML page does a recipe want?

Pure functions over HTML text, no I/O. `select_links` is the one entry point:
it normalises every href, applies the rules (their union, in document order)
and returns absolute, cleaned, de-duplicated URLs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from bs4.element import NavigableString, Tag

from ..utils import clean_url, is_blocked_url, page_key, site
from .recipe import Rule

# Characters stripped from both ends of anchor text before comparing: colons,
# punctuation and the arrows sites put in "Next →" or "« Previous".
_EDGE = " \t\r\n :;,.!?-–—|•·*()[]<>«»‹›←→\"'"
_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})


def _flatten(text: str) -> str:
    """Casefold, straighten curly quotes, collapse whitespace."""
    return " ".join(text.translate(_QUOTES).split()).casefold()


def normalise_text(text: str) -> str:
    """`_flatten`, then trim punctuation and arrows from both ends."""
    return _flatten(text).strip(_EDGE)


def normalise_href(href: str, base_url: str) -> str | None:
    """Absolute, cleaned http(s) URL for `href` as found on `base_url`, or None.

    Drops empty hrefs, same-page "#..." links, mailto:/tel:/javascript: and
    other schemes, and hosts without a dot ("http://tel:+1555..." slips through
    sites' templates now and then).
    """
    href = href.strip()
    if not href or href.startswith("#"):
        return None
    try:
        absolute = urljoin(base_url, href)
        if not re.match(r"https?://", absolute, re.IGNORECASE):
            return None
        if "." not in site(absolute):
            return None
        return clean_url(absolute)
    except ValueError:  # malformed (e.g. an unclosed IPv6 bracket)
        return None


def on_site(url: str, award_site: str) -> bool:
    """True if `url` is on `award_site` or a sub/parent domain of it.

    Both directions count so that store.award.test and award.test are one site.
    """
    host = site(url)
    return bool(host) and (
        host == award_site or host.endswith("." + award_site) or award_site.endswith("." + host)
    )


_BLOCK_TAGS = frozenset(
    "p div li dt dd tr td th h1 h2 h3 h4 h5 h6 section article ul ol dl table".split()
)
_FIELD_SPLIT = re.compile(r"[\n|\u2022\u00b7;]")
_CLIMB_LEVELS = 3


def _text_of(node) -> str:
    """Text of `node` with <br> and block-level elements as line breaks, inline tags as nothing."""
    if isinstance(node, NavigableString):
        return str(node) if type(node) is NavigableString else ""  # not comments, CDATA...
    if node.name == "br":
        return "\n"
    inner = "".join(_text_of(child) for child in node.children)
    return f"\n{inner}\n" if node.name in _BLOCK_TAGS else inner


def _text_before(node) -> tuple[str, bool]:
    """Text of the siblings before `node`, in order, and whether the scan met another link.

    Siblings are read nearest first. A sibling that is, or contains, another
    anchor ends the scan and is not read: its text belongs to that other link.
    """
    parts: list[str] = []
    met_link = False
    for sibling in node.previous_siblings:
        if isinstance(sibling, Tag) and (sibling.name == "a" or sibling.find("a") is not None):
            met_link = True
            break
        parts.append(_text_of(sibling))
    return "".join(reversed(parts)), met_link


def label_field(anchor: Tag) -> str:
    """The field that introduces `anchor`, normalised ("" if there is none).

    The text before the anchor is split into fields at line breaks (<br>,
    block elements) and at | bullets and semicolons; the last non-empty field
    is the answer, so "Publisher: Foo<br>Website: <a>" gives "website".
    If only whitespace precedes the anchor in its parent, the search climbs to
    the parent and reads what precedes that (up to 3 levels), which covers
    <dt>/<dd>, <th>/<td> and an anchor wrapped in a <span>. It never reaches
    past another link: that text is the other link's label.
    """
    node = anchor
    for _ in range(_CLIMB_LEVELS + 1):
        text, met_link = _text_before(node)
        fields = [normalise_text(f) for f in _FIELD_SPLIT.split(text)]
        fields = [f for f in fields if f]
        if fields:
            return fields[-1]
        parent = node.parent
        if met_link or not isinstance(parent, Tag) or parent.name in ("body", "html", "[document]"):
            return ""
        node = parent
    return ""


@dataclass
class _Compiled:
    """A rule plus what is needed to test an anchor quickly."""

    rule: Rule
    scoped: set[int] | None = None          # ids of anchors allowed by `scope`
    css_matched: set[int] = field(default_factory=set)
    label: str | None = None
    text: str | None = None
    url_re: re.Pattern | None = None
    exclude_re: re.Pattern | None = None
    exclude_keys: frozenset[str] = frozenset()
    used: bool = False                      # first_external has fired


def _anchors_in(elements) -> set[int]:
    """ids of the anchors that are, or sit inside, any of `elements`."""
    found: set[int] = set()
    for el in elements:
        if el.name == "a" and el.has_attr("href"):
            found.add(id(el))
        found.update(id(a) for a in el.find_all("a", href=True))
    return found


def _compile(rule: Rule, soup: BeautifulSoup) -> _Compiled:
    compiled = _Compiled(
        rule,
        url_re=re.compile(rule.url_regex) if rule.url_regex else None,
        exclude_re=re.compile(rule.exclude_regex) if rule.exclude_regex else None,
        exclude_keys=frozenset(page_key(u) for u in rule.exclude_urls),
    )
    if rule.scope:
        compiled.scoped = _anchors_in(soup.select(rule.scope))
    if rule.type == "css":
        compiled.css_matched = _anchors_in(soup.select(rule.selector))
    elif rule.type == "label":
        compiled.label = normalise_text(rule.label)
    elif rule.type == "link_text":
        compiled.text = normalise_text(rule.text)
    return compiled


def _matches(c: _Compiled, anchor: Tag, url: str) -> bool:
    """Does rule `c` select this anchor (already normalised to `url`)?"""
    if c.scoped is not None and id(anchor) not in c.scoped:
        return False
    if c.url_re and not c.url_re.search(url):
        return False
    if c.exclude_re and c.exclude_re.search(url):
        return False
    if c.exclude_keys and page_key(url) in c.exclude_keys:
        return False
    kind = c.rule.type
    if kind == "link_text":
        text = normalise_text(anchor.get_text(" "))
        return text == c.text if c.rule.match == "exact" else bool(c.text) and c.text in text
    if kind == "label":
        return bool(c.label) and label_field(anchor) == c.label
    if kind == "css":
        return id(anchor) in c.css_matched
    if kind == "wraps_img":
        return anchor.find("img") is not None
    if kind == "first_external":
        return not c.used
    return True  # "url": every anchor; url_regex and friends narrow it


def _dropped_from_extract(url: str, page_url: str, award_site: str) -> bool:
    """Links an author-website extraction never wants: shops/social, the award site, the page itself."""
    return is_blocked_url(url) or on_site(url, award_site) or page_key(url) == page_key(page_url)


def select_links(
    html: str,
    page_url: str,
    rules: tuple[Rule, ...] | list[Rule],
    award_site: str,
    *,
    extract: bool = False,
) -> list[str]:
    """Absolute URLs selected by the union of `rules`, in document order, de-duplicated.

    `page_url` is the page's final URL (links are resolved against it).
    `award_site` is `utils.site()` of the recipe's site.
    With `extract=True` links to blocked domains, to the award site and to the
    page itself are dropped first, and a `first_external` rule picks the first
    anchor that survives. Without it `first_external` is an error: it has no
    meaning in follow rules.
    """
    if not extract and any(r.type == "first_external" for r in rules):
        raise ValueError("first_external is only valid for extract")
    soup = BeautifulSoup(html or "", "html.parser")
    compiled = [_compile(rule, soup) for rule in rules]
    seen: set[str] = set()
    urls: list[str] = []
    for anchor in soup.find_all("a", href=True):
        url = normalise_href(anchor["href"], page_url)
        if url is None:
            continue
        if extract and _dropped_from_extract(url, page_url, award_site):
            continue
        hits = [c for c in compiled if _matches(c, anchor, url)]
        if not hits:
            continue
        for c in hits:
            if c.rule.type == "first_external":
                c.used = True
        key = page_key(url)
        if key not in seen:
            seen.add(key)
            urls.append(url)
    return urls
