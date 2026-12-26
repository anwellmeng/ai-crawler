"""What the service and the discovery container must agree on: how a question is
named, and how much of anything may cross between them.

Pure: the container has no database library and the service no browser.
"""

from __future__ import annotations

import hashlib
import json

MAX_PAGE = 1_500_000            # characters of a page's html that are kept
MAX_PAGES = 250                 # pages saved for one discovery,
MAX_CHARS = 150_000_000         # and characters of them
MAX_ADDRESS = 2_000
MAX_ERROR = 500
ASK_PAGES, ASK_LINKS = 30, 60   # pages a question or result shows, links on each
TITLE, LINK_TEXT, CONTEXT, LINE = 300, 200, 300, 1_000
MAX_PAIRS = 2_000               # (author website, page) pairs of a result's sample
MAX_FINDINGS, MAX_UNSETTLED, MAX_CONFLICTS, MAX_UNCHECKED, MAX_WARNINGS = 60, 10, 200, 150, 150
MAX_PUBLISHERS = 20
MAX_RECIPE = 200_000            # characters of a recipe as JSON

REFUSALS = (401, 403, 429, 503)          # HTTP answers that mean "not you"
REFUSED_PAGE = "the site refused our server"
FULL = "too many or too large pages: this one was left out"


def address(url) -> bool:
    """An http(s) address that can be stored and fetched."""
    if not isinstance(url, str) or len(url) > MAX_ADDRESS or "\x00" in url:
        return False
    try:
        url.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return url.lower().startswith(("http://", "https://"))


def question_id(question: dict) -> str:
    """A question's name, from what is asked: the same pages and links give the same id."""
    if question["kind"] == "extract":
        asked = [[p["page"], [link["url"] for link in p["links"]]] for p in question["pages"]]
    else:
        asked = [[question["page"], [link["url"] for link in question["links"]]]]
    text = json.dumps([question["kind"], asked], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()
