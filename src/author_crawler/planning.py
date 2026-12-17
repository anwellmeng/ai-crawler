"""What a run would do with a list, worked out before anything is written.

`classify` matches each site of a read list to the stored rows and says whether
it is new, has a result recent enough to reuse, has an older one, or never got a
result. It reads the database and writes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from . import db
from .config import LLM_PRICE_INPUT, LLM_PRICE_OUTPUT
from .ingest import ListPlan, stored_urls
from .runstate import local_date

DEFAULT_REUSE_DAYS = 180
MIN_REUSE_DAYS, MAX_REUSE_DAYS = 1, 3650
KINDS = ("new", "reuse", "outdated", "retry")


def reuse_days() -> int:
    """The saved reuse age in days; the default if none is saved or it can't be read."""
    try:
        days = int(db.get_setting("reuse_days", str(DEFAULT_REUSE_DAYS)))
    except (TypeError, ValueError):
        return DEFAULT_REUSE_DAYS
    return days if MIN_REUSE_DAYS <= days <= MAX_REUSE_DAYS else DEFAULT_REUSE_DAYS


@dataclass
class ReviewSite:
    url: str                       # as the list gives it
    key: str                       # utils.page_key
    kind: str                      # one of KINDS
    age_days: int | None = None    # outdated: days since the crawl; None when unknown
    stored_url: str | None = None


@dataclass
class Review:
    sites: list[ReviewSite] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(KINDS, 0))
    unusable: list[tuple[int, str]] = field(default_factory=list)
    blocked: int = 0
    repeated: int = 0
    reuse_days: int = DEFAULT_REUSE_DAYS

    def outdated(self) -> list[ReviewSite]:
        return [s for s in self.sites if s.kind == "outdated"]


def _days_ago(stamp: str | None, today: date) -> int | None:
    """Whole local calendar days between the local date of a stored UTC time and today."""
    day = local_date(stamp)
    if day is None:
        return None
    return (today - date.fromisoformat(day)).days


def classify(plan: ListPlan, reuse_days: int, today: date | None = None) -> Review:
    today = today or datetime.now().astimezone().date()
    review = Review(unusable=list(plan.unusable), blocked=plan.blocked, repeated=plan.repeated,
                    reuse_days=reuse_days)
    with db.get_conn() as conn:
        stored = stored_urls(conn, [p.key for p in plan.sites])
        for planned in plan.sites:
            url = stored.get(planned.key)
            site = ReviewSite(planned.url, planned.key, "new", stored_url=url)
            if url is not None:
                row = conn.execute(
                    """SELECT s.crawled_at, a.created_at
                       FROM authors a
                       LEFT JOIN site_results s ON s.id = (SELECT MAX(id) FROM site_results WHERE url = a.url)
                       WHERE a.url = ?""", (url,)).fetchone()
                has_snapshot = conn.execute("SELECT 1 FROM site_results WHERE url = ?", (url,)).fetchone()
                if not has_snapshot:
                    site.kind = "retry"
                else:
                    age = _days_ago(row["crawled_at"], today)
                    if age is None:
                        # Legacy: no crawl time. The crawl came after the row was made,
                        # so a young row proves a fresh result; an old one proves nothing.
                        made = _days_ago(row["created_at"], today)
                        if made is not None and made <= reuse_days:
                            site.kind = "reuse"
                        else:
                            site.kind, site.age_days = "outdated", None
                    elif age <= reuse_days:
                        site.kind = "reuse"
                    else:
                        site.kind, site.age_days = "outdated", age
            review.sites.append(site)
            review.counts[site.kind] += 1
    return review


# ── The cost estimate ─────────────────────────────────────────────────────────

ESTIMATE_SNAPSHOTS = 500   # the latest snapshots with tokens that the estimate looks at
ESTIMATE_MINIMUM = 20      # fewer than this and there is no estimate


def _percentile(ordered: list[float], p: float) -> float:
    """The p-th percentile (0-100) of a sorted list, by linear interpolation."""
    position = (len(ordered) - 1) * p / 100
    below = int(position)
    above = min(below + 1, len(ordered) - 1)
    return ordered[below] + (ordered[above] - ordered[below]) * (position - below)


def estimate(review: Review, refresh) -> dict:
    """What Claude would cost for this review: {sites, low, high, per_site}. `refresh` is "all",
    "none" or the urls of the outdated sites to fetch again; reused sites cost nothing.
    per_site is the median cost of the last 500 analyses that recorded tokens, low and high
    are sites times the 25th and 75th percentile (low_each and high_each are one site's); with fewer than 20 analyses all three are None."""
    if refresh == "all":
        again = len(review.outdated())
    elif isinstance(refresh, (list, tuple, set)):
        chosen = set(refresh)
        again = sum(1 for s in review.outdated() if s.url in chosen)
    else:
        again = 0
    sites = review.counts.get("new", 0) + review.counts.get("retry", 0) + again
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT input_tokens, output_tokens FROM site_results "
            "WHERE input_tokens IS NOT NULL AND output_tokens IS NOT NULL ORDER BY id DESC LIMIT ?",
            (ESTIMATE_SNAPSHOTS,)).fetchall()
    if len(rows) < ESTIMATE_MINIMUM:
        return {"sites": sites, "low": None, "high": None, "per_site": None, "low_each": None, "high_each": None}
    costs = sorted((r["input_tokens"] * LLM_PRICE_INPUT + r["output_tokens"] * LLM_PRICE_OUTPUT) / 1_000_000
                   for r in rows)
    low_each, high_each = _percentile(costs, 25), _percentile(costs, 75)   # the page needs these to recompute
    return {"sites": sites, "per_site": _percentile(costs, 50), "low": sites * low_each, "high": sites * high_each,
            "low_each": low_each, "high_each": high_each}
