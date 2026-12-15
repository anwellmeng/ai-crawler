"""Scrape author website URLs from Page Turner Awards (pageturnerawards.com).

Three phases:
  Phase 1: Fetch 5 hardcoded year listing pages, collect award category links.
  Phase 2: Fetch each category page, collect individual winner page links ("See more").
  Phase 3: Fetch each winner page, extract the author's personal website URL.
Output: two-column CSV (author_website_url, pageturner_winner_url) for pipeline ingestion.
"""
from __future__ import annotations

import argparse
import csv
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from urllib.parse import urlparse as _urlparse

from author_crawler.config import INPUTS_DIR
from author_crawler.utils import is_blocked_url

DEFAULT_OUTPUT = INPUTS_DIR / "pageturner_authors.csv"

# All year listing pages — 2025 has two separate pages
YEAR_PAGES = [
    "https://pageturnerawards.com/2022-award-winners",
    "https://pageturnerawards.com/2023-award-winners",
    "https://pageturnerawards.com/2024-award-winners",
    "https://pageturnerawards.com/2025-award-winners",
    "https://pageturnerawards.com/2025-award-results",
]

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; research-bot/1.0)"}
WORKERS = 10


# ---------------------------------------------------------------------------
# Phase 1 — collect award category page URLs from year listing pages
# ---------------------------------------------------------------------------

def collect_category_links() -> list[str]:
    """Return all award category page URLs from the hardcoded year listing pages."""
    seen: set[str] = set()
    links: list[str] = []
    for page_url in YEAR_PAGES:
        try:
            resp = requests.get(page_url, headers=HEADERS, timeout=15)
            resp.raise_for_status()
        except requests.RequestException as e:
            print(f"  Warning: failed to fetch {page_url}: {e}")
            continue
        soup = BeautifulSoup(resp.text, "html.parser")
        count_before = len(links)
        for a in soup.find_all("a", href=True):
            href = _to_absolute(a["href"], page_url)
            if href and _is_category_link(href) and href not in seen:
                seen.add(href)
                links.append(href)
        print(f"  {page_url}: +{len(links) - count_before} category links")
    print(f"Phase 1 complete: {len(links)} category links")
    return links


def _is_category_link(url: str) -> bool:
    """True if url looks like an award category listing page (not a year index page)."""
    if "pageturnerawards.com" not in url:
        return False
    path = url.split("pageturnerawards.com", 1)[-1].split("?")[0].rstrip("/")
    # Exclude the year listing pages themselves
    if re.match(r"^/20\d\d-award-(winners|results)$", path):
        return False
    # Must reference a year in range 2022–2025 and contain "award"
    return bool(re.search(r"/20(22|23|24|25)-", path)) and "award" in path.lower()


# ---------------------------------------------------------------------------
# Phase 2 — collect individual winner page URLs from category pages
# ---------------------------------------------------------------------------

def collect_winner_links(category_links: list[str]) -> list[str]:
    """Return deduplicated individual winner/profile page URLs. Concurrent."""
    seen: set[str] = set()
    links: list[str] = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(_scrape_category, url): url for url in category_links}
        for future in as_completed(futures):
            cat_url = futures[future]
            cat_links = future.result()
            new = [l for l in cat_links if l not in seen]
            seen.update(new)
            links.extend(new)
            if cat_links:
                print(f"  {cat_url}: {len(cat_links)} winner links ({len(new)} new)")
    print(f"Phase 2 complete: {len(links)} total winner links")
    return links


def _scrape_category(cat_url: str) -> list[str]:
    """Fetch a category page and return all individual winner/finalist page URLs."""
    try:
        resp = requests.get(cat_url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"  Warning: failed to fetch {cat_url}: {e}")
        return []
    soup = BeautifulSoup(resp.text, "html.parser")
    found: list[str] = []
    seen_local: set[str] = set()
    for a in soup.find_all("a", href=True):
        text = a.get_text(strip=True).lower()
        href = _to_absolute(a["href"], cat_url)
        if not href or href in seen_local:
            continue
        if text == "see more" or _is_winner_link(href):
            seen_local.add(href)
            found.append(href)
    return found


def _is_winner_link(url: str) -> bool:
    """True if url is an individual award submission or user profile page."""
    if "pageturnerawards.com" not in url:
        return False
    path = url.split("pageturnerawards.com", 1)[-1].split("?")[0]
    return bool(
        re.match(r"/[a-z-]+-award-20\d\d/", path)
        or re.match(r"/users/[^/]+$", path)
    )


# ---------------------------------------------------------------------------
# Phase 3 — extract author website from each winner page
# ---------------------------------------------------------------------------

def extract_author_websites(winner_links: list[str]) -> list[tuple[str, str]]:
    """Return (author_website_url, winner_page_url) pairs. Concurrent."""
    results: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(_fetch_author_url, link): link for link in winner_links}
        for future in as_completed(futures):
            winner_url = futures[future]
            author_url = future.result()
            if author_url:
                results.append((author_url, winner_url))
    print(f"Phase 3 complete: {len(results)} author websites found")
    return results


def _fetch_author_url(winner_url: str) -> str | None:
    """Fetch an individual page and return the first external personal website URL."""
    try:
        resp = requests.get(winner_url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"  Warning: failed to fetch {winner_url}: {e}")
        return None
    soup = BeautifulSoup(resp.text, "html.parser")
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if not href.startswith("http"):
            continue
        if "pageturnerawards.com" in href:
            continue
        # Skip malformed links like http://tel:+... that slip through
        netloc = _urlparse(href).netloc
        if not netloc or "." not in netloc:
            continue
        if is_blocked_url(href):
            continue
        return href
    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _to_absolute(href: str, base: str) -> str | None:
    """Expand relative hrefs; return None for anchors and mailto links."""
    if not href or href.startswith("#") or href.startswith("mailto:"):
        return None
    return urljoin(base, href)


# ---------------------------------------------------------------------------
# Output + CLI
# ---------------------------------------------------------------------------

def write_csv(rows: list[tuple[str, str]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["author_website_url", "pageturner_winner_url"])
        writer.writerows(rows)
    print(f"Wrote {len(rows)} URLs to {output_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Scrape author website URLs from Page Turner Awards"
    )
    parser.add_argument(
        "--output", type=Path, default=DEFAULT_OUTPUT,
        help=f"Output CSV path (default: {DEFAULT_OUTPUT})",
    )
    args = parser.parse_args()

    print("Phase 1: collecting award category links from year listing pages")
    category_links = collect_category_links()

    print("\nPhase 2: collecting individual winner links from category pages")
    winner_links = collect_winner_links(category_links)

    print("\nPhase 3: extracting author websites from winner pages")
    rows = extract_author_websites(winner_links)

    write_csv(rows, args.output)


if __name__ == "__main__":
    main()
