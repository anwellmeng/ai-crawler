"""Shared utilities used across pipeline stages."""

from __future__ import annotations

import re
from urllib.parse import urlparse, urlsplit, urlunsplit

from .config import BLOCKED_DOMAINS

_TRACKING_PARAMS = {"fbclid", "gclid", "msclkid", "igshid", "mc_cid", "mc_eid", "srsltid"}
_DEFAULT_PORTS = {"http": "80", "https": "443"}
GENERIC_SUBDOMAINS = frozenset({"store", "shop", "news", "blog", "awards"})   # no use as a recipe name


def is_blocked_url(url: str, domains: frozenset = BLOCKED_DOMAINS) -> bool:
    """Return True if url's domain is in `domains` (subdomains included)."""
    netloc = urlparse(url).netloc.lower().removeprefix("www.")
    return any(netloc == d or netloc.endswith("." + d) for d in domains)


def _is_route(fragment: str) -> bool:
    """A fragment that names a page ("#!/book/1", "#/book/1"), not a spot on one."""
    return fragment.startswith("!") or (fragment.startswith("/") and len(fragment) > 1)


def _is_tracking(param: str) -> bool:
    name = param.split("=")[0].lower()
    return name.startswith("utm_") or name in _TRACKING_PARAMS


def site(url: str) -> str:
    """Lowercase host without a leading "www." or trailing dot: the unit for "same site"."""
    return (urlparse(url).hostname or "").removeprefix("www.").rstrip(".")


def page_key(url: str) -> str:
    """Host + path + query (+ route fragment): identifies a page whatever the
    scheme, www, trailing slash or ordinary fragment."""
    parsed = urlparse(url)
    key = site(url) + parsed.path.rstrip("/")
    if parsed.query:
        key += "?" + parsed.query
    if _is_route(parsed.fragment):
        key += "#" + parsed.fragment
    return key


def clean_url(url: str) -> str:
    """Normalise only what can't change the page: scheme and host case, a
    trailing host dot, the default port, tracking parameters and plain fragments.
    Other parameters keep their order and encoding; no slash, www or scheme change."""
    parts = urlsplit(url.strip())
    userinfo, at, hostport = parts.netloc.rpartition("@")
    host, colon, port = hostport.rpartition(":")
    if not colon or not port.isdigit():
        host, port = hostport, ""
    elif port == _DEFAULT_PORTS.get(parts.scheme.lower()):
        port = ""
    host = host.lower().rstrip(".")
    netloc = userinfo + at + host + (":" + port if port else "")
    query = "&".join(p for p in parts.query.split("&") if p and not _is_tracking(p))
    fragment = parts.fragment if _is_route(parts.fragment) else ""
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, query, fragment))


def derive_name(url: str) -> str:
    """Host without www., first label (after a generic subdomain such as "store."), anything but letters and digits as '_'."""
    labels = site(url).split(".")
    label = labels[1] if len(labels) >= 3 and labels[0] in GENERIC_SUBDOMAINS else labels[0]
    return re.sub(r"[^A-Za-z0-9]+", "_", label).strip("_") or "site"
