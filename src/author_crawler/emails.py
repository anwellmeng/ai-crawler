"""
Decide which model-reported emails are safe to bulk-send.

Outreach goes out in bulk, so a wrong address costs more than a missed one.
The model proposes addresses and types; this module checks them against the
page text. Only an address that is verifiably on the page, and typed as the
author or a representative, is sorted into the sendable lists.

Pure functions: no database, no SDK.
"""

from __future__ import annotations

import html
import re
import unicodedata

from .config import FREE_MAIL_DOMAINS, JUNK_EMAIL_DOMAINS

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")

_WELL_FORMED = re.compile(
    r"[a-z0-9_%+'\-]+(?:\.[a-z0-9_%+'\-]+)*"          # local part, no empty dot parts
    r"@(?:[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?\.)+[a-z]{2,24}"
)

_REP_TYPES = {"agent", "publicist", "booking"}


# ── Sorting ───────────────────────────────────────────────────────────────────

def _clean(address: str) -> str:
    address = address.strip().lower()
    if address.startswith("mailto:"):
        address = address[len("mailto:"):]
    return address.strip()


def _is_junk(address: str) -> bool:
    """Malformed, an image filename, or on a placeholder/platform domain."""
    if not _WELL_FORMED.fullmatch(address) or address.endswith(IMAGE_EXTENSIONS):
        return True
    domain = address.rsplit("@", 1)[1]
    return any(domain == d or domain.endswith("." + d) for d in JUNK_EMAIL_DOMAINS)


def sort_emails(
    found: list[tuple[str, str]], markdown: str
) -> tuple[list[str], list[str], list[str]]:
    """Sort (address, type) pairs into (author, rep, check) lists.

    author and rep are what may be bulk-sent. Anything the model typed "other",
    or that is not verifiably on the page, goes to check. Junk is dropped.
    Each address appears once, in the first list it qualified for. If the model
    gave one address conflicting types and one was "other", it goes to check,
    whatever the order.
    """
    page = _prepare(markdown)  # once per site, not once per address
    kinds: dict[str, list[str]] = {}
    for raw, kind in found:
        address = _clean(raw)
        if not _is_junk(address):
            kinds.setdefault(address, []).append(kind)

    author: list[str] = []
    rep: list[str] = []
    check: list[str] = []
    for address, given in kinds.items():
        kind = "other" if any(k != "author" and k not in _REP_TYPES for k in given) else given[0]
        if not on_page(address, page):
            check.append(address)
        elif kind == "author":
            author.append(address)
        elif kind in _REP_TYPES:
            rep.append(address)
        else:
            check.append(address)
    return author, rep, check


# ── Page markers ──────────────────────────────────────────────────────────────
# The crawl stores each page behind a marker line so a later stage can tell
# which page an address came from. The format lives here, in one place.

_MARKER_RE = re.compile(r"^<!-- page: (.+?) -->[ \t]*\n?", re.MULTILINE)


def page_marker(url: str) -> str:
    return f"<!-- page: {url} -->\n"


def split_pages(markdown: str) -> list[tuple[str, str]]:
    """The (url, text) of each marked page. Text before the first marker is ignored."""
    parts = _MARKER_RE.split(markdown)  # [before, url, text, url, text, ...]
    return [(parts[i], parts[i + 1]) for i in range(1, len(parts) - 1, 2)]


def source_pages(addresses: list[str], markdown: str) -> list[str]:
    """Distinct URLs of the first page each address appears on, in order.

    Returns [] when the markdown has no page markers.
    """
    pages = [(url, _prepare(text)) for url, text in split_pages(markdown)]
    found: list[str] = []
    for address in addresses:
        for url, page in pages:
            if on_page(address, page):
                if url not in found:
                    found.append(url)
                break
    return found


# ── Page verification ─────────────────────────────────────────────────────────

# Invisible characters that sites sprinkle into addresses.
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))
_MD_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")
# "janeATsiteDOTcom": AT/DOT only count when jammed between lowercase/digits.
_TIGHT_AT = re.compile(r"(?<=[a-z0-9])AT(?=[a-z0-9])")
_TIGHT_DOT = re.compile(r"(?<=[a-z0-9])DOT(?=[a-z0-9])")


def _prepare(markdown: str) -> str:
    """Normalise page text for address matching. Call once per site."""
    text = html.unescape(markdown)
    text = text.replace("%40", "@").replace("%20", " ")
    text = unicodedata.normalize("NFKC", text).translate(_INVISIBLE)
    text = _MD_ESCAPE.sub(r"\1", text)
    text = _TIGHT_AT.sub("@", text)
    text = _TIGHT_DOT.sub(".", text)
    return text.lower()


# Building blocks. Spaces are capped and never include newlines, so no pattern
# can run away on a 250,000-character page.
_SP = r"[ \t]{0,3}"
_OPEN, _CLOSE = r"[\[({<]", r"[\])}>]"

_DOT_WORDS = r"dot|d0t|period|punkt|punto|point"
_AT_WORDS = r"at sign|at symbol|at|a t|arroba"
_DASH_WORDS = r"dash|hyphen"
_UNDERSCORE_WORDS = r"underscore"


def _written(words: str) -> str:
    """A word in brackets "[dot]" or between markers "*dot*", spaces allowed around."""
    return (
        _SP
        + r"(?:" + _OPEN + _SP + r"(?:" + words + r")" + _SP + _CLOSE
        + r"|\*(?:" + words + r")\*|_(?:" + words + r")_|-(?:" + words + r")-)"
        + _SP
    )


def _bare(words: str) -> str:
    """A bare word with whitespace on both sides: "jane at site dot com"."""
    return r"[ \t]+(?:" + words + r")[ \t]+"


_DOT_OBFUSCATED = _written(_DOT_WORDS + r"|\.") + "|" + _bare(_DOT_WORDS)
_PLAIN_DOT = _SP + r"\." + _SP


def _dot(group: str | None) -> str:
    """One "." of the address. A named group records that it was obfuscated."""
    if group is None:
        return f"(?:{_DOT_OBFUSCATED}|{_PLAIN_DOT})"
    return f"(?:(?P<{group}>{_DOT_OBFUSCATED})|{_PLAIN_DOT})"


_AT = (
    r"(?:" + _SP + "@" + _SP
    + "|" + _written(_AT_WORDS + "|@")
    + "|(?P<bare_at>" + _bare(_AT_WORDS) + "))"
)
_DASH = r"(?:-|" + _written(_DASH_WORDS) + "|" + _bare(_DASH_WORDS) + ")"
_UNDERSCORE = r"(?:_|" + _written(_UNDERSCORE_WORDS) + "|" + _bare(_UNDERSCORE_WORDS) + ")"

# Whole-address boundaries. [^\W_] is a unicode letter or digit, not underscore:
# "_jane@site.com_" (Markdown italics) must match, "my_jane@site.com" must not.
_BEFORE = r"(?<![^\W_])(?<![.%+\-])(?<![^\W_]_)"
_AFTER = r"(?![^\W_]|-)(?!\.[^\W_])(?!(?:" + _DOT_OBFUSCATED + r")[ \t]*[^\W_])"


def _address_regex(address: str) -> re.Pattern[str]:
    local, domain = address.split("@", 1)

    def literal(text: str, dot_group: str | None) -> str:
        parts = []
        dots = 0
        for ch in text:
            if ch == ".":
                parts.append(_dot(f"{dot_group}{dots}" if dot_group else None))
                dots += 1
            elif ch == "-":
                parts.append(_DASH)
            elif ch == "_":
                parts.append(_UNDERSCORE)
            else:
                parts.append(re.escape(ch))
        return "".join(parts)

    return re.compile(_BEFORE + literal(local, None) + _AT + literal(domain, "dd") + _AFTER)


def on_page(email: str, page: str) -> bool:
    """True if `email` is written out in full on `page`, plain or de-obfuscated.

    `page` must come from _prepare(). A regex is built from the address rather
    than rewriting the page, so a page cannot be turned into an address by a
    clever rewrite. Whole-address matching stops "jane@site.com" from being
    verified by "xjane@site.com" or "jane@site.com.au".
    """
    domain = email.rsplit("@", 1)[1]
    pattern = _address_regex(email)
    dot_groups = [f"dd{i}" for i in range(domain.count("."))]
    pos = 0
    while (m := pattern.search(page, pos)) is not None:
        if m.group("bare_at") is None:
            return True
        # A bare "at" is also ordinary English ("visit me at janedoe.com"), so
        # it only counts for free-mail or when the domain is also obfuscated.
        if domain in FREE_MAIL_DOMAINS or any(m.group(g) for g in dot_groups):
            return True
        pos = m.start() + 1
    return False


# ── Links ─────────────────────────────────────────────────────────────────────

def _link_key(link: str) -> str:
    return html.unescape(link).strip().lower().rstrip("/")


def links_on_page(links: list[str], markdown: str) -> list[str]:
    """Keep http(s) links that really appear in the page, once each.

    Case, a trailing slash and HTML entities (&amp;) are ignored. The whole URL
    must match: "https://x.com/con" is not on a page that only has
    "https://x.com/contact".
    """
    page = html.unescape(markdown).lower()
    kept: list[str] = []
    seen: set[str] = set()
    for link in links:
        link = link.strip()
        key = _link_key(link)
        if key in seen or not re.match(r"https?://", key):
            continue
        seen.add(key)
        pattern = (
            r"(?<![a-z0-9])" + re.escape(key) + r"/?"
            r"(?![a-z0-9_~%@+=&#?/\-])(?!\.[a-z0-9])(?!:\d)"
        )
        if re.search(pattern, page):
            kept.append(link)
    return kept
