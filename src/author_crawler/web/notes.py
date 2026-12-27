"""The evaluation's note in plain words, for the page only. export._note keeps
its own wording for the CSV and the desktop."""

from __future__ import annotations

import re

from .. import mail

# A failed refresh holds its own "; ", so it stays in one piece.
_REFRESH = r"Refresh on [^;]*? failed \(.*?\); showing the result from [^;]+"
_PARTS = re.compile(rf"\s*(?:({_REFRESH})|([^;]+(?:;(?! )[^;]*)*))")   # ";" alone can be in a web address
_DEAD = re.compile(r"(\S+): (does not accept mail|domain does not exist|no mail server|" + re.escape(mail._UNCHECKED) + ")")
_REMOVED = re.compile(r"(\d+) address(?:es)? removed: on your do-not-email list")
# The reason can hold ": " itself, so the address is what comes last.
_UNREACHABLE = re.compile(r"unreachable: (?:(.*): )?(https?://\S+)")
_FIXED = {
    "rep_emails from an inner page: may be the publisher's":
        "The agent or publicist address came from an inner page and may be the publisher's.",
    "not crawled yet": "Not visited yet.",
    "not analyzed yet": "Not read by Claude yet.",
    "check_emails: not for bulk sending": "Addresses to check by hand aren't for bulk sending.",
}
_PREFIXED = (("email already listed for ", "An address here is kept for {}, where it was found first."),
             ("blocked: ", "{} refused our server."),
             ("blank: ", "The page at {} was empty."),
             ("parked: ", "The page at {} is a parked domain, not an author's website."),
             ("error_page: ", "The page at {} showed an error."),
             ("out of time: ", "Ran out of time before {}."),
             ("exported before: ", "Exported before: {}."),
             ("page_status: ", "The page looked like: {}."))


def _words(part: str) -> str | None:
    """The sentence for one known part, None to leave it out, else the part."""
    if part.startswith("from "):
        return None  # each address already shows its page
    if part in _FIXED:
        return _FIXED[part]
    for prefix, sentence in _PREFIXED:
        if part.startswith(prefix):
            return sentence.format(part[len(prefix):])
    if found := _REMOVED.fullmatch(part):
        count = int(found[1])
        return f"{count} address{'' if count == 1 else 'es'} left out: on the do-not-email list."
    if found := _UNREACHABLE.fullmatch(part):
        reason, url = found.groups()
        return f"{url} couldn't be reached{f' ({reason})' if reason else ''}."
    if found := _DEAD.fullmatch(part):
        domain, reason = found.groups()
        if reason == mail._UNCHECKED:  # not the same as dead: it may well take mail
            return f"Mail to {domain} couldn't be checked yet."
        return f"Mail to {domain} can't be delivered ({reason})."
    return part


def plain(note: str) -> str:
    parts = [(refresh or other).strip() for refresh, other in _PARTS.findall(note or "")]
    return " ".join(filter(None, (_words(p) for p in parts if p)))
