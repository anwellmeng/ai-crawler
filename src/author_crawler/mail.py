"""Mail-server check: does an address's domain accept mail at all?

An address on a dead domain bounces, and bounces hurt the sender's reputation.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import dns.exception
import dns.resolver

_LIFETIME = 5.0  # seconds per query
_WORKERS = 10


def _problem(domain: str) -> str | None:
    """Why `domain` can't take mail, or None if it can. Never raises."""
    for attempt in range(2):
        try:
            # The trailing dot makes the name absolute, so a local search
            # domain can't turn "example.com" into "example.com.office.lan".
            answer = dns.resolver.resolve(domain.rstrip(".") + ".", "MX", lifetime=_LIFETIME)
            if all(r.exchange.to_text() == "." for r in answer):
                return "does not accept mail"  # null MX, RFC 7505
            return None
        except dns.resolver.NXDOMAIN:
            return "domain does not exist"
        except dns.resolver.NoAnswer:
            return "no mail server"
        except Exception:  # timeout, SERVFAIL, bad name, no resolver configured…
            continue
    return "could not be checked"


def check_domains(domains: set[str]) -> dict[str, str]:
    """Only the domains with a problem, each with a short reason."""
    if not domains:
        return {}
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        results = pool.map(_problem, sorted(domains))
    return {d: p for d, p in zip(sorted(domains), results) if p}
