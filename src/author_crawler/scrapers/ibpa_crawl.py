"""
Scrape author/publisher website URLs from the IBPA Book Awards (ibpabookaward.org).

Reads a categories CSV (Category, URL) and for each category page extracts every
"Click to Purchase" link that points to an external author or publisher site.
Amazon, social media, and other non-author domains are silently filtered out.

Output: two-column CSV ready to feed into author_crawler ingest.
  author_website_url  — the external purchase/author URL
  ibpa_category_url   — the category page it was found on

Usage:
  python3 -m author_crawler.scrapers.ibpa_crawl
  python3 -m author_crawler.scrapers.ibpa_crawl --categories-csv categories.csv
  python3 -m author_crawler.scrapers.ibpa_crawl --output data/inputs/ibpa_authors.csv
"""

import argparse
import asyncio
import csv
import logging
from pathlib import Path
from typing import List, Set, Tuple
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from crawl4ai import AsyncWebCrawler, CrawlerRunConfig

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler("ibpa_crawl.log"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

CATEGORIES_CSV = "categories.csv"
OUTPUT_CSV     = "data/inputs/ibpa_authors.csv"
MAX_CONCURRENT = 5
MAX_RETRIES    = 2

_BLOCKED_DOMAINS: frozenset = frozenset([
    # Amazon storefronts and shorteners
    "amazon.com", "amazon.co.uk", "amazon.ca", "amazon.com.au",
    "amazon.de", "amazon.fr", "amazon.es", "amazon.it",
    "amzn.to", "a.co",
    # Social media
    "facebook.com", "fb.com",
    "instagram.com",
    "twitter.com", "x.com",
    "linkedin.com",
    "youtube.com", "youtu.be",
    "tiktok.com",
    "pinterest.com",
    # Book catalogues (not author contact pages)
    "goodreads.com",
    # Site itself
    "ibpabookaward.org",
])


# ── Helpers ───────────────────────────────────────────────────────────────────

def _is_blocked(url: str) -> bool:
    domain = urlparse(url).netloc.lower()
    return any(
        domain == d or domain.endswith("." + d)
        for d in _BLOCKED_DOMAINS
    )


def _purchase_urls_from_html(html: str) -> List[str]:
    """Return all non-blocked hrefs from 'Click to Purchase' anchors on the page."""
    soup = BeautifulSoup(html or "", "html.parser")
    seen: Set[str] = set()
    urls: List[str] = []

    for a in soup.find_all("a", href=True):
        if a.get_text(strip=True).lower() != "click to purchase":
            continue
        href = a["href"].strip()
        if not href or not href.startswith("http"):
            continue
        if _is_blocked(href):
            logger.debug("Blocked URL skipped: %s", href)
            continue
        if href not in seen:
            seen.add(href)
            urls.append(href)

    return urls


def _read_categories(path: str) -> List[Tuple[str, str]]:
    """Read (Category, URL) pairs from the categories CSV."""
    rows: List[Tuple[str, str]] = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            name = row.get("Category", "").strip()
            url  = row.get("URL", "").strip()
            if url:
                rows.append((name, url))
    return rows


# ── Core crawl ────────────────────────────────────────────────────────────────

async def _process_category(
    crawler: AsyncWebCrawler,
    category_name: str,
    category_url: str,
    semaphore: asyncio.Semaphore,
) -> List[Tuple[str, str]]:
    """Fetch one category page and return [(author_url, category_url), …]."""
    async with semaphore:
        config = CrawlerRunConfig(word_count_threshold=0, verbose=False)
        for attempt in range(MAX_RETRIES):
            try:
                logger.info("Fetching category '%s': %s", category_name, category_url)
                result = await crawler.arun(url=category_url, config=config)
                if not result.success:
                    raise RuntimeError(result.error_message)

                urls = _purchase_urls_from_html(result.html)
                logger.info("  '%s': %d purchase URLs found.", category_name, len(urls))
                return [(url, category_url) for url in urls]

            except Exception as exc:
                logger.error(
                    "Attempt %d failed for %s: %s", attempt + 1, category_url, exc
                )
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)

        logger.error("Giving up on %s after %d attempts.", category_url, MAX_RETRIES)
        return []


# ── CLI & entry point ─────────────────────────────────────────────────────────

def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape purchase URLs from IBPA Book Awards category pages.",
    )
    parser.add_argument(
        "--categories-csv",
        default=CATEGORIES_CSV,
        help=f"Path to the categories CSV (Category, URL columns). Default: {CATEGORIES_CSV}",
    )
    parser.add_argument(
        "--output",
        default=OUTPUT_CSV,
        help=f"CSV output path. Default: {OUTPUT_CSV}",
    )
    return parser.parse_args()


async def main() -> None:
    args = _parse_args()
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)

    categories = _read_categories(args.categories_csv)
    if not categories:
        logger.error("No categories found in %s. Aborting.", args.categories_csv)
        return

    logger.info(
        "Starting IBPA crawl: %d categories → %s", len(categories), args.output
    )

    crawler = AsyncWebCrawler()
    await crawler.start()

    try:
        semaphore = asyncio.Semaphore(MAX_CONCURRENT)
        tasks = [
            _process_category(crawler, name, url, semaphore)
            for name, url in categories
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        seen_authors: Set[str] = set()
        rows: List[Tuple[str, str]] = []
        failed = 0

        for res in results:
            if isinstance(res, Exception):
                logger.error("Task exception: %s", res)
                failed += 1
                continue
            for author_url, category_url in res:
                if author_url not in seen_authors:
                    seen_authors.add(author_url)
                    rows.append((author_url, category_url))

        logger.info(
            "Crawl complete: %d unique author URLs from %d categories "
            "(%d categories failed).",
            len(rows), len(categories), failed,
        )

        with open(args.output, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["author_website_url", "ibpa_category_url"])
            writer.writerows(rows)

        logger.info("Wrote %d rows to %s.", len(rows), args.output)

    finally:
        await crawler.close()


if __name__ == "__main__":
    asyncio.run(main())
