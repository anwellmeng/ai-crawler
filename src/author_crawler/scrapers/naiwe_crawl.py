"""
Scrape author website URLs from NAIWE (National Association of Independent
Writers and Editors) book review pages (news.naiwe.org).

Each review page contains a line like:
  Author: [Author Name](https://authorsite.com/)

This script reads a list of review page URLs, fetches each one, and extracts
the author's external website link.  Amazon and social media URLs are filtered
out automatically.

Output: single-column CSV ready to feed into author_crawler ingest.
  author_website_url — the author's external website

Usage:
  python3 -m author_crawler.scrapers.naiwe_crawl
  python3 -m author_crawler.scrapers.naiwe_crawl --input data/inputs/naiwe_authors.csv
  python3 -m author_crawler.scrapers.naiwe_crawl --output data/inputs/naiwe_out.csv
"""

import argparse
import asyncio
import csv
import logging
import re
from pathlib import Path
from typing import List, Optional, Set
from urllib.parse import urlparse

from crawl4ai import AsyncWebCrawler, CrawlerRunConfig

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler("naiwe_crawl.log"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

INPUT_CSV      = "data/inputs/naiwe_authors.csv"
OUTPUT_CSV     = "data/inputs/naiwe_out.csv"
MAX_CONCURRENT = 5
MAX_RETRIES    = 2

# Matches the markdown author link pattern:  Author: [Name](https://...)
# The URL is captured in group 1.
_AUTHOR_LINK_RE = re.compile(
    r"Author\s*:\s*\[.*?\]\((https?://[^)]+)\)",
    re.IGNORECASE,
)

_BLOCKED_DOMAINS: frozenset = frozenset([
    "amazon.com", "amazon.co.uk", "amazon.ca", "amazon.com.au",
    "amazon.de", "amazon.fr", "amazon.es", "amazon.it",
    "amzn.to", "a.co",
    "facebook.com", "fb.com",
    "instagram.com",
    "twitter.com", "x.com",
    "linkedin.com",
    "youtube.com", "youtu.be",
    "tiktok.com",
    "pinterest.com",
    "goodreads.com",
    "bookshop.org",
    "barnesandnoble.com",
    "naiwe.com", "news.naiwe.org",
])


# ── Helpers ───────────────────────────────────────────────────────────────────

def _is_blocked(url: str) -> bool:
    domain = urlparse(url).netloc.lower().lstrip("www.")
    return any(
        domain == d or domain.endswith("." + d)
        for d in _BLOCKED_DOMAINS
    )


def _markdown_to_text(markdown) -> str:
    if isinstance(markdown, str):
        return markdown
    return (
        getattr(markdown, "raw_markdown", None)
        or getattr(markdown, "fit_markdown", None)
        or str(markdown or "")
    )


def _extract_author_url(markdown) -> Optional[str]:
    """Find the author website URL in the page's markdown."""
    text = _markdown_to_text(markdown)
    m = _AUTHOR_LINK_RE.search(text)
    if not m:
        return None
    url = m.group(1).strip().rstrip(")")
    if _is_blocked(url):
        logger.debug("Blocked author URL skipped: %s", url)
        return None
    return url


def _read_review_urls(path: str) -> List[str]:
    """Read review page URLs from a plain-text or single-column CSV."""
    urls: List[str] = []
    with open(path, newline="", encoding="utf-8") as f:
        for line in f:
            line = line.strip().strip('"')
            if line.startswith("http"):
                urls.append(line)
    return urls


# ── Core crawl ────────────────────────────────────────────────────────────────

async def _process_review(
    crawler: AsyncWebCrawler,
    review_url: str,
    semaphore: asyncio.Semaphore,
) -> Optional[str]:
    """Fetch one review page and return the author's website URL, or None."""
    async with semaphore:
        config = CrawlerRunConfig(word_count_threshold=0, verbose=False)
        for attempt in range(MAX_RETRIES):
            try:
                logger.info("Fetching: %s", review_url)
                result = await crawler.arun(url=review_url, config=config)
                if not result.success:
                    raise RuntimeError(result.error_message or "unknown error")

                author_url = _extract_author_url(result.markdown)
                if author_url:
                    logger.info("  → %s", author_url)
                else:
                    logger.warning("  !! No author URL found on %s", review_url)
                return author_url

            except Exception as exc:
                logger.error(
                    "Attempt %d failed for %s: %s", attempt + 1, review_url, exc
                )
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)

        logger.error("Giving up on %s after %d attempts.", review_url, MAX_RETRIES)
        return None


# ── CLI & entry point ─────────────────────────────────────────────────────────

def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape author website URLs from NAIWE book review pages.",
    )
    parser.add_argument(
        "--input",
        default=INPUT_CSV,
        help=f"CSV/text file with review page URLs (one per line). Default: {INPUT_CSV}",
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

    review_urls = _read_review_urls(args.input)
    if not review_urls:
        logger.error("No review URLs found in %s. Aborting.", args.input)
        return

    logger.info(
        "Starting NAIWE crawl: %d review pages → %s",
        len(review_urls), args.output,
    )

    crawler = AsyncWebCrawler()
    await crawler.start()

    try:
        semaphore = asyncio.Semaphore(MAX_CONCURRENT)
        tasks = [
            _process_review(crawler, url, semaphore)
            for url in review_urls
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        seen: Set[str] = set()
        author_urls: List[str] = []

        for res in results:
            if isinstance(res, Exception):
                logger.error("Task exception: %s", res)
                continue
            if res and res not in seen:
                seen.add(res)
                author_urls.append(res)

        logger.info(
            "Crawl complete: %d unique author URLs from %d review pages.",
            len(author_urls), len(review_urls),
        )

        with open(args.output, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["author_website_url"])
            writer.writerows([[url] for url in author_urls])

        logger.info("Wrote %d rows to %s.", len(author_urls), args.output)

    finally:
        await crawler.close()


if __name__ == "__main__":
    asyncio.run(main())
