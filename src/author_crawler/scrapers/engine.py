"""Run a recipe: seeds -> layers of listing pages -> extract pages -> rows.

The engine fetches pages through a `Fetcher` and selects links with `rules`.
It never writes to the pipeline database; its output is the CSV that
`python3 -m author_crawler ingest` reads.

A wrong URL is worse than a missed one (outreach goes out in bulk), so an
extract page that offers several different sites for a one-author page is
skipped and reported, never guessed at.
"""

from __future__ import annotations

import asyncio
import csv
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..utils import page_key, site
from .fetch import FetchError, Fetcher, Page, make_fetcher
from .publishers import author_names, split_publisher_links
from .recipe import Layer, Pagination, Recipe, Seeds, Var
from .rules import on_site, select_links

logger = logging.getLogger(__name__)

SAMPLE_PAGINATION_PAGES = 2   # listing pages read per listing in sample mode
_NOT_FOUND = (404, 410)       # the normal end of a paginated listing
CSV_HEADER = ["author_website_url", "source_url"]


class EngineError(ValueError):
    """The run cannot start (missing input, impossible override)."""


@dataclass
class RunResult:
    rows: list[tuple[str, str]] = field(default_factory=list)   # (author_url, source_page_url)
    pages_fetched: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)  # (url, reason)
    no_match: list[str] = field(default_factory=list)            # extract pages with no link
    ambiguous: list[tuple[str, list[str]]] = field(default_factory=list)  # (page, sites)
    layer_counts: list[tuple[int, int]] = field(default_factory=list)     # per layer: (pages, links)
    publishers: list[tuple[str, str, str]] = field(default_factory=list)  # dropped: (url, page, reason)


# ── Seeds ─────────────────────────────────────────────────────────────────────

def ordinal(n: int) -> str:
    """19 -> "19th" (11, 12 and 13 take "th")."""
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


_ordinal = ordinal   # old name


def _var_values(var: Var) -> list[str]:
    if var.range is None:
        return list(var.values or ())
    first, last = var.range
    step = 1 if last >= first else -1
    return [ordinal(n) if var.format == "ordinal" else str(n) for n in range(first, last + step, step)]


def expand_seeds(
    seeds: Seeds,
    *,
    input_urls: list[str] | None = None,
    year_range: tuple[int, int] | None = None,
) -> list[str]:
    """The seed URLs, de-duplicated, in order. `year_range` overrides the `year` variable."""
    if year_range is not None and not (seeds.template and any(n == "year" for n, _ in seeds.vars)):
        raise EngineError("--start-year/--end-year need a recipe whose seeds template has a 'year' variable")
    if seeds.input:
        if not input_urls:
            raise EngineError("this recipe reads its start URLs from a file: give --input FILE with at least one URL")
        urls = list(input_urls)
    elif seeds.urls is not None:
        urls = list(seeds.urls)
    else:
        urls = [seeds.template]
        for name, var in seeds.vars:
            if name == "year" and year_range is not None:
                var = Var(range=year_range, format=var.format)
            urls = [u.replace("{" + name + "}", v) for u in urls for v in _var_values(var)]
    return _dedupe(urls)


def _dedupe(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    kept = []
    for url in urls:
        key = page_key(url)
        if key not in seen:
            seen.add(key)
            kept.append(url)
    return kept


def read_input_urls(path: str | Path) -> list[str]:
    """http(s) URLs from a CSV: in each row the first cell that is exactly a URL.

    Rows without one (a header such as `Category,URL`, blank lines) are skipped.
    Scanning for the first URL cell, rather than taking column 0, lets a
    `Category,URL` file work as well as a one-column file.
    """
    urls = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.reader(f):
            for cell in row:
                cell = cell.strip()
                if cell.lower().startswith(("http://", "https://")) and not any(c.isspace() for c in cell):
                    urls.append(cell)
                    break
    return _dedupe(urls)


# ── Pagination ────────────────────────────────────────────────────────────────

def _with_one_trailing_slash(url: str) -> str:
    """`url` without query and fragment, its path ending in exactly one slash."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + "/", "", ""))


def pagination_url(pagination: Pagination, base_url: str, k: int) -> str:
    """URL of listing page k (0 = the first) for `path` and `query` pagination."""
    if pagination.type == "path":
        if k == 0:
            return base_url
        built = pagination.template.replace("{url}", _with_one_trailing_slash(base_url)).replace("{n}", str(k + 1))
        query = urlsplit(base_url).query
        return built + ("?" + query if query and "?" not in built else "")  # keep e.g. ?cat=7
    if pagination.first_bare and k == 0:
        return base_url
    parts = urlsplit(base_url)
    new = {pagination.param: str(pagination.start + k * pagination.step), **dict(pagination.extra)}
    out: list[tuple[str, str]] = []
    placed: set[str] = set()
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
        if name in new:                            # replace in place; drop repeats
            if name in placed:
                continue
            placed.add(name)
            value = new[name]
        out.append((name, value))
    out.extend((n, v) for n, v in new.items() if n not in placed)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(out), ""))


# ── Fetching helpers ──────────────────────────────────────────────────────────

class _Run:
    """State shared by the steps of one run."""

    def __init__(self, recipe: Recipe, fetcher: Fetcher, sample: int | None, progress: Callable[[str], None]):
        self.recipe = recipe
        self.fetcher = fetcher
        self.sample = sample
        self.progress = progress
        self.result = RunResult()
        self.authors: dict[str, list[str]] = {}  # extract page -> names, for skip_publishers
        self.award_site = site(recipe.site)
        self._slots = asyncio.Semaphore(recipe.concurrency)

    async def fetch(self, url: str, *, report_not_found: bool = True) -> Page | None:
        """The page, or None after recording the failure (unless it is an expected 404)."""
        async with self._slots:
            try:
                page = await self.fetcher.fetch(url)
            except FetchError as exc:
                logger.info("fetch failed %s: %s", url, exc.reason)
                if report_not_found or exc.status not in _NOT_FOUND:
                    self.result.failed.append((url, exc.reason))
                return None
        self.result.pages_fetched += 1
        return page

    def site_links(self, page: Page, rules) -> list[str]:
        """Follow links: selected by `rules` and on the award site."""
        links = select_links(page.html, page.final_url, rules, self.award_site)
        return [u for u in links if on_site(u, self.award_site)]


# ── Layers ────────────────────────────────────────────────────────────────────

async def _walk(
    run: _Run,
    start_url: str,
    pagination: Pagination,
    max_pages: int,
    links_of: Callable[[Page], list[str]],
) -> list[tuple[str, str]]:
    """(link, page it was found on) from one listing and all its pagination pages, one after another.

    Stops when a page fails, has no link not already seen in this walk
    (sites that repeat their last page forever), or `max_pages` is reached.
    """
    limit = min(max_pages, SAMPLE_PAGINATION_PAGES) if run.sample else max_pages
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    visited: set[str] = set()
    url: str | None = start_url if pagination.type in ("none", "next") else pagination_url(pagination, start_url, 0)
    for k in range(limit):
        if url is None or (pagination.type == "next" and page_key(url) in visited):
            break
        visited.add(page_key(url))
        page = await run.fetch(url, report_not_found=(k == 0))
        if page is None:
            break
        new = [u for u in links_of(page) if page_key(u) not in seen]
        seen.update(page_key(u) for u in new)
        found.extend((u, url) for u in new)
        if not new:
            break
        url = _next_page_url(run, page, pagination, start_url, k)
    return found


async def _walk_listing(run: _Run, start_url: str, layer: Layer) -> list[str]:
    """The follow links of one listing and its pagination pages."""
    found = await _walk(run, start_url, layer.pagination, layer.max_pages, lambda page: run.site_links(page, layer.follow))
    return [link for link, _ in found]


def _next_page_url(run: _Run, page: Page, pagination: Pagination, start_url: str, k: int) -> str | None:
    if pagination.type == "none":
        return None
    if pagination.type == "next":
        links = run.site_links(page, (pagination.rule,))
        return links[0] if links else None
    return pagination_url(pagination, start_url, k + 1)


async def _run_layer(run: _Run, index: int, layer: Layer, pages: list[str]) -> list[str]:
    walked = await asyncio.gather(*(_walk_listing(run, url, layer) for url in pages))
    links = _dedupe([u for found in walked for u in found])
    run.result.layer_counts.append((len(pages), len(links)))
    run.progress(f"Layer {index + 1}: {len(pages)} pages -> {len(links)} links")
    return links[: run.sample] if run.sample else links


# ── Extract ───────────────────────────────────────────────────────────────────

async def _extract_page(run: _Run, url: str) -> list[tuple[str, str]]:
    extract = run.recipe.extract
    if extract.per_page == "many":
        return await _extract_many(run, url)
    page = await run.fetch(url)
    if page is None:
        return []
    links = select_links(page.html, page.final_url, extract.rules, run.award_site, extract=True)
    if not links:
        run.result.no_match.append(url)
        return []
    sites = sorted({site(link) for link in links})
    if len(sites) > 1:
        logger.info("ambiguous page %s: %s", url, ", ".join(sites))
        run.result.ambiguous.append((url, sites))
        return []
    if extract.skip_publishers_authors:
        run.authors[url] = author_names(page.html, extract.skip_publishers_authors)
    return [(links[0], url)]


async def _extract_many(run: _Run, url: str) -> list[tuple[str, str]]:
    """Every extract link of a list page and of the pages after it (extract.pagination)."""
    extract = run.recipe.extract
    rows = await _walk(
        run, url, extract.pagination, extract.max_pages,
        lambda page: select_links(page.html, page.final_url, extract.rules, run.award_site, extract=True),
    )
    if not rows and url not in {u for u, _ in run.result.failed}:
        run.result.no_match.append(url)
    return rows


async def _run_extract(run: _Run, pages: list[str]) -> None:
    if run.sample:
        pages = pages[: run.sample]
    per_page = await asyncio.gather(*(_extract_page(run, url) for url in pages))
    rows = [row for page_rows in per_page for row in page_rows]
    if run.recipe.extract.skip_publishers_authors:  # needs the whole run, so before de-duplication
        rows, run.result.publishers = split_publisher_links(rows, run.authors)
        for link, source, reason in run.result.publishers:
            logger.info("publisher link dropped on %s: %s (%s)", source, link, reason)
    seen: set[str] = set()
    for author, source in rows:
        key = page_key(author)
        if key not in seen:                   # the same author on several pages: first wins
            seen.add(key)
            run.result.rows.append((author, source))
    run.progress(f"Extract: {len(pages)} pages -> {len(run.result.rows)} author URLs")


# ── Entry points ──────────────────────────────────────────────────────────────

async def run_recipe(
    recipe: Recipe,
    fetcher: Fetcher,
    *,
    input_urls: list[str] | None = None,
    sample: int | None = None,
    year_range: tuple[int, int] | None = None,
    progress: Callable[[str], None] = print,
) -> RunResult:
    """Walk `recipe` with `fetcher` and return the rows and a report of what went wrong.

    `sample=N` is a dry run: the first seed only, at most 2 pages of each
    listing, and at most N pages carried into each next layer and into extract.
    """
    run = _Run(recipe, fetcher, sample, progress)
    pages = expand_seeds(recipe.seeds, input_urls=input_urls, year_range=year_range)
    if sample:
        pages = pages[:1]
    for index, layer in enumerate(recipe.layers):
        pages = await _run_layer(run, index, layer, pages)
    await _run_extract(run, pages)
    return run.result


async def scrape(recipe: Recipe, **kwargs) -> RunResult:
    """`run_recipe` with the fetcher the recipe asks for (opened and closed here)."""
    # Fail on missing input or a bad year override before a browser is started.
    expand_seeds(recipe.seeds, input_urls=kwargs.get("input_urls"), year_range=kwargs.get("year_range"))
    async with make_fetcher(recipe.fetcher, recipe.concurrency, recipe.delay) as fetcher:
        return await run_recipe(recipe, fetcher, **kwargs)


def summary_lines(result: RunResult, limit: int = 10) -> list[str]:
    """A short report: what was fetched, what failed, which pages were skipped and why."""
    lines = [
        f"{len(result.rows)} author URLs from {result.pages_fetched} pages fetched; "
        f"{len(result.failed)} failed, {len(result.no_match)} had no match, {len(result.ambiguous)} ambiguous"
        + (f", {len(result.publishers)} publisher links dropped" if result.publishers else "")
    ]
    lines += [f"  failed: {url} ({reason})" for url, reason in result.failed[:limit]]
    lines += [f"  ambiguous (skipped): {url} -> {', '.join(sites)}" for url, sites in result.ambiguous[:limit]]
    lines += [f"  dropped ({reason}): {page} -> {url}" for url, page, reason in result.publishers[:limit]]
    hidden = sum(max(len(found) - limit, 0) for found in (result.failed, result.ambiguous, result.publishers))
    if hidden:
        lines.append(f"  ... and {hidden} more (see logs/pipeline.log)")
    return lines


def write_rows(rows: list[tuple[str, str]], path: str | Path) -> None:
    """Write the ingest CSV: header `author_website_url,source_url`, UTF-8, parents created."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADER)
        writer.writerows(rows)
