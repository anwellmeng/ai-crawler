import argparse
import asyncio
import csv
import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Set
from urllib.parse import urljoin, urlparse, urlunparse

from crawl4ai import AsyncWebCrawler, CrawlerRunConfig

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler("finalist_crawl.log"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)

# Constants
BASE_URL = "https://www.indieexcellence.com"
START_ANNUAL = 19
END_ANNUAL = 13
OUTPUT_CSV = "indie_excellence_finalists.csv"
MAX_CONCURRENT = 5
MAX_RETRIES = 2

MARKDOWN_IMAGE_LINK_REGEX = re.compile(
    r"\[!\[[^\]]*\]\([^)]*\)[^\]]*\]\((https?://[^)\s]+)\)",
    re.IGNORECASE,
)

EXCLUDED_DOMAINS = {
    "indieexcellence.com",
    "static.wixstatic.com",
    "google.com",
    "facebook.com",
    "instagram.com",
}


def ordinal(number: int) -> str:
    """Return the English ordinal used in Indie Excellence finalists URLs."""
    if 10 <= number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def annual_finalists_url(annual_number: int) -> str:
    """Build an annual finalists URL such as /19th-annual-finalists."""
    return f"{BASE_URL}/{ordinal(annual_number)}-annual-finalists"


def annual_finalists_urls(start: int, end: int) -> List[str]:
    """Build annual finalists URLs inclusively, descending by default."""
    step = -1 if start >= end else 1
    return [annual_finalists_url(number) for number in range(start, end + step, step)]


def normalize_url(url: str, base: str = BASE_URL) -> Optional[str]:
    """Normalize and validate an HTTP URL."""
    if not url:
        return None

    try:
        url = url.strip()
        if not url or url.startswith(("#", "mailto:", "tel:", "javascript:")):
            return None

        parsed = urlparse(url)
        if not parsed.scheme:
            url = urljoin(base, url)
            parsed = urlparse(url)

        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None

        return urlunparse(
            (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                parsed.path.rstrip("/"),
                "",
                "",
                "",
            )
        )
    except Exception as e:
        logger.error(f"URL normalization failed for {url}: {e}")
        return None


def is_allowed_author_url(url: str) -> bool:
    """Return True for external author/book links and False for site chrome."""
    parsed = urlparse(url)
    domain = parsed.netloc.lower()
    return not any(
        domain == excluded or domain.endswith(f".{excluded}")
        for excluded in EXCLUDED_DOMAINS
    )


def ordered_unique(urls: Iterable[str]) -> List[str]:
    """Deduplicate URLs while preserving source order."""
    seen: Set[str] = set()
    unique_urls: List[str] = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            unique_urls.append(url)
    return unique_urls


def extract_author_urls_from_html(html: str, page_url: str) -> List[str]:
    """Extract author website URLs from a finalists page.

    Indie Excellence finalists pages expose finalist links directly on the page.
    The finalist entries are image links, while most navigation links are plain
    text links. Requiring an image keeps the extraction focused on finalist cards.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    author_urls: List[str] = []

    for link in soup.find_all("a", href=True):
        if not link.find("img"):
            continue

        normalized = normalize_url(link["href"], base=page_url)
        if normalized and is_allowed_author_url(normalized):
            author_urls.append(normalized)

    return ordered_unique(author_urls)


def markdown_to_text(markdown: Any) -> str:
    """Return plain markdown text across Crawl4AI result shapes."""
    if isinstance(markdown, str):
        return markdown

    return (
        getattr(markdown, "raw_markdown", None)
        or getattr(markdown, "fit_markdown", None)
        or str(markdown or "")
    )


def extract_author_urls_from_markdown(markdown: Any, page_url: str) -> List[str]:
    """Extract author URLs from Crawl4AI markdown image links."""
    author_urls: List[str] = []
    markdown_text = markdown_to_text(markdown)

    for match in MARKDOWN_IMAGE_LINK_REGEX.findall(markdown_text):
        normalized = normalize_url(match, base=page_url)
        if normalized and is_allowed_author_url(normalized):
            author_urls.append(normalized)

    return ordered_unique(author_urls)


async def process_finalists_page(
    crawler: AsyncWebCrawler,
    page_url: str,
    semaphore: asyncio.Semaphore,
) -> List[Dict[str, str]]:
    """Crawl one annual finalists page and extract author website rows."""
    async with semaphore:
        config = CrawlerRunConfig(
            word_count_threshold=100,
            verbose=False,
        )

        for attempt in range(MAX_RETRIES):
            try:
                logger.info(f"Fetching finalists page: {page_url}")
                result = await crawler.arun(url=page_url, config=config)

                if not result.success:
                    raise RuntimeError(result.error_message)

                author_urls = extract_author_urls_from_html(result.html, page_url)
                if not author_urls:
                    author_urls = extract_author_urls_from_markdown(result.markdown, page_url)

                if not author_urls:
                    logger.warning(f"No author URLs found on {page_url}")
                    return []

                logger.info(f"Found {len(author_urls)} author URLs on {page_url}")
                return [
                    {
                        "annual_finalists_url": page_url,
                        "author_website_url": author_url,
                    }
                    for author_url in author_urls
                ]
            except Exception as e:
                logger.error(f"Attempt {attempt + 1} failed for {page_url}: {e}")
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(2**attempt)
                else:
                    logger.error(f"Failed to process {page_url} after {MAX_RETRIES} attempts")
                    return []

    return []


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract author website URLs from National Indie Excellence annual finalists pages.",
    )
    parser.add_argument(
        "--start",
        type=int,
        default=START_ANNUAL,
        help=f"First annual finalists page number to crawl. Default: {START_ANNUAL}.",
    )
    parser.add_argument(
        "--end",
        type=int,
        default=END_ANNUAL,
        help=f"Last annual finalists page number to crawl, inclusive. Default: {END_ANNUAL}.",
    )
    parser.add_argument(
        "--output",
        default=OUTPUT_CSV,
        help=f"CSV output path. Default: {OUTPUT_CSV}.",
    )
    return parser.parse_args()


async def main() -> None:
    """Main execution function."""
    args = parse_args()
    page_urls = annual_finalists_urls(args.start, args.end)

    logger.info(
        "Starting National Indie Excellence Awards finalists crawl for annual pages: "
        f"{args.start} through {args.end}"
    )

    crawler = AsyncWebCrawler()
    await crawler.start()

    try:
        semaphore = asyncio.Semaphore(MAX_CONCURRENT)
        tasks = [process_finalists_page(crawler, url, semaphore) for url in page_urls]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        valid_results: List[Dict[str, str]] = []
        seen_author_urls: Set[str] = set()

        for result in results:
            if isinstance(result, Exception):
                logger.error(f"Task exception: {result}")
                continue

            for row in result:
                author_url = row["author_website_url"]
                if author_url in seen_author_urls:
                    continue
                seen_author_urls.add(author_url)
                valid_results.append(row)

        if valid_results:
            with open(args.output, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(
                    f,
                    fieldnames=["author_website_url", "annual_finalists_url"],
                )
                writer.writeheader()
                writer.writerows(valid_results)
            logger.info(f"Successfully wrote {len(valid_results)} records to {args.output}")
        else:
            logger.error("No valid results extracted")
    finally:
        await crawler.close()


if __name__ == "__main__":
    asyncio.run(main())
