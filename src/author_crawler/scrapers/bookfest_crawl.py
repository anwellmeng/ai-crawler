"""
Scrape author website URLs from The Book Fest (thebookfest.com).

Two phases:
  1. Collect all book page URLs from every season listing page (spring + fall,
     2020 through start_year), following pagination until a 404 or empty page.
  2. Fetch each book page and extract the "Author's Website" link.
     Books without a valid author website link are silently skipped.

Output: two-column CSV ready to feed into author_crawler ingest.
  author_website_url  — the author's external website
  bookfest_book_url   — the book detail page it was found on

Usage:
  python3 -m author_crawler.scrapers.bookfest_crawl
  python3 -m author_crawler.scrapers.bookfest_crawl --start-year 2026 --end-year 2020
  python3 -m author_crawler.scrapers.bookfest_crawl --output data/inputs/bookfest_authors.csv
"""

import argparse
import asyncio
import csv
import logging
from pathlib import Path
from typing import List, Optional, Set, Tuple
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from crawl4ai import AsyncWebCrawler, CrawlerRunConfig

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler("bookfest_crawl.log"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

BASE_URL       = "https://www.thebookfest.com"
OUTPUT_CSV     = "data/inputs/bookfest_authors.csv"
MAX_CONCURRENT = 10
MAX_RETRIES    = 2


# ── URL helpers ───────────────────────────────────────────────────────────────

def _season_urls(start_year: int, end_year: int) -> List[str]:
    """All season listing URLs from start_year down to end_year (both inclusive)."""
    urls = []
    for year in range(start_year, end_year - 1, -1):
        for season in ("spring", "fall"):
            urls.append(f"{BASE_URL}/pavillion/books-{season}-{year}/")
    return urls


def _page_url(season_url: str, page: int) -> str:
    return season_url if page == 1 else f"{season_url}page/{page}/"


# ── HTML extraction ───────────────────────────────────────────────────────────

# Path prefixes on thebookfest.com that are never book detail pages.
_NON_BOOK_PREFIXES = (
    "/pavillion/", "/programming/", "/wp-", "/cdn-cgi/",
    "/award-winners", "/signup", "/dashboard",
    "/bookfest-book-awards", "/grand-prize-giveaway", "/critiki-bar",
)


def _book_urls_from_html(html: str) -> List[str]:
    """Return all book-detail hrefs found on a season listing page.

    Book cards always wrap a cover image, so we use <img> presence to
    distinguish them from plain navigation links. This handles both URL
    formats used across different seasons:
      - New (2021+): https://www.thebookfest.com/book/{slug}/
      - Old (2020):  https://www.thebookfest.com/{slug}/
    """
    soup = BeautifulSoup(html or "", "html.parser")
    seen: Set[str] = set()
    urls: List[str] = []
    site_prefix = BASE_URL + "/"

    for a in soup.find_all("a", href=True):
        if not a.find("img"):
            continue  # book cards always contain a cover image
        href = a["href"].strip()
        if not href.startswith(site_prefix):
            continue
        # Normalise to the path portion for prefix checks
        path = "/" + href[len(site_prefix):]
        if path == "/" or any(path.startswith(p) for p in _NON_BOOK_PREFIXES):
            continue
        if href not in seen:
            seen.add(href)
            urls.append(href)
    return urls


def _author_website_from_html(html: str) -> Optional[str]:
    """
    Return the Author's Website href from a book detail page, or None.

    Skips anchors with missing, empty, or '#' hrefs, and any href that
    stays on thebookfest.com itself.
    """
    soup = BeautifulSoup(html or "", "html.parser")
    for a in soup.find_all("a", href=True):
        if a.get_text(strip=True).lower() != "author's website":
            continue
        href = a["href"].strip()
        if not href or href == "#" or not href.startswith("http"):
            return None
        parsed = urlparse(href)
        if not parsed.netloc or "thebookfest.com" in parsed.netloc:
            return None
        return href
    return None


# ── Phase 1: collect book URLs ────────────────────────────────────────────────

async def _collect_season_books(
    crawler: AsyncWebCrawler,
    season_url: str,
) -> List[str]:
    """Paginate one season listing and return all book page URLs."""
    config = CrawlerRunConfig(word_count_threshold=0, verbose=False)
    all_books: List[str] = []
    seen: Set[str] = set()
    page = 1

    while True:
        url = _page_url(season_url, page)
        logger.info("Phase 1: fetching %s", url)

        page_books: List[str] = []
        for attempt in range(MAX_RETRIES):
            try:
                result = await crawler.arun(url=url, config=config)
                if not result.success:
                    # 404 or other failure — no more pages for this season
                    logger.info("  %s returned no success (page %d), stopping.", season_url, page)
                    return all_books
                page_books = _book_urls_from_html(result.html)
                break
            except Exception as exc:
                logger.error("Attempt %d failed for %s: %s", attempt + 1, url, exc)
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)

        if not page_books:
            logger.info("  No books on page %d of %s, stopping.", page, season_url)
            break

        new = [u for u in page_books if u not in seen]
        seen.update(new)
        all_books.extend(new)
        logger.info("  page %d: +%d books (season total %d)", page, len(new), len(all_books))
        page += 1

    return all_books


async def collect_all_book_urls(
    crawler: AsyncWebCrawler,
    start_year: int,
    end_year: int,
) -> List[str]:
    """Phase 1: iterate all seasons sequentially, collect all book URLs."""
    seasons = _season_urls(start_year, end_year)
    all_books: List[str] = []
    seen: Set[str] = set()

    for season_url in seasons:
        season_books = await _collect_season_books(crawler, season_url)
        new = [u for u in season_books if u not in seen]
        seen.update(new)
        all_books.extend(new)
        logger.info("Season %s: %d new books (running total %d)", season_url, len(new), len(all_books))

    logger.info("Phase 1 complete: %d book URLs collected.", len(all_books))
    return all_books


# ── Phase 2: extract author websites ─────────────────────────────────────────

async def _process_book_page(
    crawler: AsyncWebCrawler,
    book_url: str,
    semaphore: asyncio.Semaphore,
) -> Optional[Tuple[str, str]]:
    """Fetch one book page and return (author_website_url, book_url) or None."""
    async with semaphore:
        config = CrawlerRunConfig(word_count_threshold=0, verbose=False)
        for attempt in range(MAX_RETRIES):
            try:
                result = await crawler.arun(url=book_url, config=config)
                if not result.success:
                    raise RuntimeError(result.error_message)
                author_url = _author_website_from_html(result.html)
                if not author_url:
                    logger.debug("No author website: %s", book_url)
                return (author_url, book_url) if author_url else None
            except Exception as exc:
                logger.error("Attempt %d failed for %s: %s", attempt + 1, book_url, exc)
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)

        logger.error("Giving up on %s after %d attempts.", book_url, MAX_RETRIES)
        return None


# ── CLI & entry point ─────────────────────────────────────────────────────────

def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape author website URLs from The Book Fest.",
    )
    parser.add_argument(
        "--start-year",
        type=int,
        default=2026,
        help="Most recent year to crawl. Default: 2026.",
    )
    parser.add_argument(
        "--end-year",
        type=int,
        default=2020,
        help="Oldest year to crawl, inclusive. Default: 2020.",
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

    logger.info(
        "Starting Book Fest crawl: %d–%d → %s",
        args.start_year, args.end_year, args.output,
    )

    crawler = AsyncWebCrawler()
    await crawler.start()

    try:
        # ── Phase 1 ───────────────────────────────────────────────────────────
        book_urls = await collect_all_book_urls(crawler, args.start_year, args.end_year)
        if not book_urls:
            logger.error("No book URLs collected. Aborting.")
            return

        # ── Phase 2 ───────────────────────────────────────────────────────────
        logger.info(
            "Phase 2: extracting author websites from %d book pages (concurrency=%d)…",
            len(book_urls), MAX_CONCURRENT,
        )
        semaphore = asyncio.Semaphore(MAX_CONCURRENT)
        tasks = [_process_book_page(crawler, url, semaphore) for url in book_urls]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        seen_authors: Set[str] = set()
        rows: List[Tuple[str, str]] = []
        skipped = 0

        for res in results:
            if isinstance(res, Exception):
                logger.error("Task exception: %s", res)
                skipped += 1
                continue
            if res is None:
                skipped += 1
                continue
            author_url, book_url = res
            if author_url not in seen_authors:
                seen_authors.add(author_url)
                rows.append((author_url, book_url))

        logger.info(
            "Phase 2 complete: %d unique author URLs (%d books skipped — no website).",
            len(rows), skipped,
        )

        # ── Write CSV ─────────────────────────────────────────────────────────
        with open(args.output, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["author_website_url", "bookfest_book_url"])
            writer.writerows(rows)

        logger.info("Wrote %d rows to %s.", len(rows), args.output)

    finally:
        await crawler.close()


if __name__ == "__main__":
    asyncio.run(main())
