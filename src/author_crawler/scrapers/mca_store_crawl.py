"""
Scrape author website URLs from the Mom's Choice Awards store.

Two phases:
  1. Collect all product page URLs from the category listing
  2. Extract the "Website:" field from each product page

Output: CSV with a single `author_website_url` column, ready to feed into
the pipeline via `author_crawler ingest`.

Usage:
  python3 -m author_crawler.scrapers.mca_store_crawl
  python3 -m author_crawler.scrapers.mca_store_crawl --output data/inputs/mca_store_authors.csv
  python3 -m author_crawler.scrapers.mca_store_crawl --category-url https://store.momschoiceawards.com/category/3
"""

import argparse
import asyncio
import csv
import logging
import re
from pathlib import Path
from typing import List, Optional, Set
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from crawl4ai import AsyncWebCrawler, CrawlerRunConfig

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler("mca_store_crawl.log"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

CATEGORY_URL   = "https://store.momschoiceawards.com/category/6"
BASE_URL       = "https://store.momschoiceawards.com"
OUTPUT_CSV     = "data/inputs/mca_store_authors.csv"
MAX_CONCURRENT = 10
MAX_RETRIES    = 2
PAGE_LIMIT     = 100   # products per category page request

_PRODUCT_URL_RE = re.compile(
    r"https://store\.momschoiceawards\.com/product/\d+$"
)


# ── Phase 1: collect product URLs ─────────────────────────────────────────────

def _product_urls_from_html(html: str) -> List[str]:
    """Extract all /product/[ID] URLs from a category page."""
    soup = BeautifulSoup(html or "", "html.parser")
    urls: List[str] = []
    seen: Set[str] = set()
    for wrap in soup.select(".product-wrap"):
        for a in wrap.find_all("a", href=True):
            href = a["href"].strip()
            if not href.startswith("http"):
                href = urljoin(BASE_URL, href)
            if _PRODUCT_URL_RE.match(href) and href not in seen:
                seen.add(href)
                urls.append(href)
    return urls


async def collect_product_urls(
    crawler: AsyncWebCrawler,
    category_url: str,
) -> List[str]:
    """
    Phase 1: scrape the category page(s) to gather all product URLs.

    Paginates through the category listing using PAGE_LIMIT per page until
    a page returns fewer products than PAGE_LIMIT (signals last page).
    """
    config = CrawlerRunConfig(word_count_threshold=0, verbose=False)
    all_urls: List[str] = []
    seen: Set[str] = set()
    offset = 0

    while True:
        page_url = f"{category_url}?limit={PAGE_LIMIT}&offset={offset}"
        logger.info(f"Phase 1: fetching {page_url}")
        page_urls: List[str] = []

        for attempt in range(MAX_RETRIES):
            try:
                res = await crawler.arun(url=page_url, config=config)
                if not res.success:
                    raise RuntimeError(res.error_message)
                page_urls = _product_urls_from_html(res.html)
                break
            except Exception as exc:
                logger.error(f"Attempt {attempt + 1} failed for {page_url}: {exc}")
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)

        if not page_urls:
            logger.info("No more products found — pagination complete.")
            break

        new = [u for u in page_urls if u not in seen]
        seen.update(new)
        all_urls.extend(new)
        logger.info(
            f"  offset={offset}: +{len(new)} products (total {len(all_urls)})"
        )

        offset += PAGE_LIMIT

    logger.info(f"Phase 1 complete: {len(all_urls)} product URLs collected.")
    return all_urls


# ── Phase 2: extract author website from each product page ────────────────────

def _website_url_from_html(html: str) -> Optional[str]:
    """Extract the Website: field from a product detail page."""
    soup = BeautifulSoup(html or "", "html.parser")
    for sku_div in soup.select(".pro-details-sku"):
        strong = sku_div.find("strong")
        if strong and strong.get_text(strip=True).rstrip(":") == "Website":
            a = sku_div.find("a", href=True)
            if a:
                return a["href"].strip()
    return None


async def process_product_page(
    crawler: AsyncWebCrawler,
    product_url: str,
    semaphore: asyncio.Semaphore,
) -> Optional[str]:
    """Fetch one product page and return the author website URL, or None."""
    async with semaphore:
        config = CrawlerRunConfig(word_count_threshold=0, verbose=False)
        for attempt in range(MAX_RETRIES):
            try:
                result = await crawler.arun(url=product_url, config=config)
                if not result.success:
                    raise RuntimeError(result.error_message)
                website = _website_url_from_html(result.html)
                if not website:
                    logger.warning(f"No Website field: {product_url}")
                return website
            except Exception as exc:
                logger.error(
                    f"Attempt {attempt + 1} failed for {product_url}: {exc}"
                )
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)

        logger.error(f"Giving up on {product_url} after {MAX_RETRIES} attempts.")
        return None


# ── CLI & entry point ─────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape author website URLs from the Mom's Choice Awards store.",
    )
    parser.add_argument(
        "--output",
        default=OUTPUT_CSV,
        help=f"CSV output path. Default: {OUTPUT_CSV}",
    )
    parser.add_argument(
        "--category-url",
        default=CATEGORY_URL,
        help=f"Store category URL to scrape. Default: {CATEGORY_URL}",
    )
    return parser.parse_args()


async def main() -> None:
    args = parse_args()
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)

    crawler = AsyncWebCrawler()
    await crawler.start()

    try:
        # ── Phase 1: collect product URLs ─────────────────────────────────────
        product_urls = await collect_product_urls(crawler, args.category_url)
        if not product_urls:
            logger.error("No product URLs collected. Aborting.")
            return

        # ── Phase 2: extract author websites ──────────────────────────────────
        logger.info(
            f"Phase 2: extracting author websites from "
            f"{len(product_urls)} product pages (concurrency={MAX_CONCURRENT})…"
        )
        semaphore = asyncio.Semaphore(MAX_CONCURRENT)
        tasks = [
            process_product_page(crawler, url, semaphore)
            for url in product_urls
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Deduplicate and collect
        seen: Set[str] = set()
        author_urls: List[str] = []
        missing = 0

        for website in results:
            if isinstance(website, Exception):
                logger.error(f"Task exception: {website}")
                missing += 1
                continue
            if website is None:
                missing += 1
                continue
            if website not in seen:
                seen.add(website)
                author_urls.append(website)

        logger.info(
            f"Phase 2 complete: {len(author_urls)} unique author URLs "
            f"({missing} product pages had no Website field or failed)."
        )

        # ── Write CSV ─────────────────────────────────────────────────────────
        with open(args.output, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["author_website_url"])
            writer.writerows([[url] for url in author_urls])

        logger.info(f"Wrote {len(author_urls)} rows to {args.output}.")

    finally:
        await crawler.close()


if __name__ == "__main__":
    asyncio.run(main())
