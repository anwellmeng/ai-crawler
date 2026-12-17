"""Mail-server check: does an address's domain accept mail at all?

An address on a dead domain bounces, and bounces hurt the sender's reputation.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import dns.exception
import dns.resolver

_LIFETIME = 5.0  # seconds per query
_WORKERS = 10
_UNCHECKED = "could not be checked"
RETRY_UNANSWERED_MINUTES = 15  # views look an unanswered domain up again after this long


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
    return _UNCHECKED


def check_domains(domains: set[str]) -> dict[str, str]:
    """Only the domains with a problem, each with a short reason."""
    if not domains:
        return {}
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        results = pool.map(_problem, sorted(domains))
    return {d: p for d, p in zip(sorted(domains), results) if p}


def store_problems(checked: set[str], problems: dict[str, str]) -> None:
    """Remember the answers for `checked` (a domain not in `problems` takes mail).
    "could not be checked" is stored too, but cached_problems asks again once it
    is older than RETRY_UNANSWERED_MINUTES."""
    from .db import get_conn
    rows = [(d, problems.get(d, "")) for d in checked]
    if rows:
        with get_conn() as conn:
            conn.executemany(
                "INSERT INTO domain_checks (domain, problem, checked_at) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(domain) DO UPDATE SET problem = excluded.problem, checked_at = excluded.checked_at",
                rows)


def cached_problems(domains: set[str], *, recheck: bool = False) -> dict[str, str]:
    """Same meaning as check_domains (only bad domains are in the result), but
    looks up only the domains with no stored answer, or all of them with
    `recheck`, and stores what it learns."""
    from .db import get_conn
    domains = {d for d in domains if d}
    if not domains:
        return {}
    known: dict[str, str] = {}
    if not recheck:
        with get_conn() as conn:
            for chunk in _chunks(sorted(domains)):
                marks = ",".join("?" * len(chunk))
                known.update({r["domain"]: r["problem"] for r in conn.execute(
                    f"""SELECT domain, problem FROM domain_checks WHERE domain IN ({marks})
                        AND NOT (problem = ? AND checked_at <= datetime('now', ?))""",
                    (*chunk, _UNCHECKED, f"-{RETRY_UNANSWERED_MINUTES} minutes"))})
    fresh = domains - set(known)
    found = check_domains(fresh) if fresh else {}  # looked up in this module, so a test can patch it
    store_problems(fresh, found)
    return {d: p for d, p in {**known, **found}.items() if p and d in domains}


def checked_at(domains: set[str]) -> str | None:
    """The oldest stored check among `domains`, or None if any has none (an unanswered one is none)."""
    from .db import get_conn
    if not domains:
        return None
    with get_conn() as conn:
        stamps = []
        for chunk in _chunks(sorted(domains)):
            marks = ",".join("?" * len(chunk))
            stamps += [r[0] for r in conn.execute(
                f"SELECT checked_at FROM domain_checks WHERE domain IN ({marks}) AND problem != ?",
                (*chunk, _UNCHECKED))]
    return min(stamps) if len(stamps) == len(domains) else None


def _chunks(items: list[str], size: int = 500):
    for i in range(0, len(items), size):
        yield items[i:i + size]
