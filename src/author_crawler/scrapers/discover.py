"""DOM-first discovery: one award-site URL in, a verified recipe (or a named open question) out.

Discovery reads fetched pages, proposes a structure and accepts it only when it is
verified on fetched pages. When the DOM cannot settle a decision it says so with an
`Unsettled` result and writes no recipe. Only if the caller passes an `Asker`
(discover_llm.LLMAsker) are the "extract" and "structure" questions put to Claude, once
each: Claude only labels links; the rule is still derived and verified here, so the
DOM-only behaviour is unchanged without an asker.

A wrong author URL is worse than a missed one, so every heuristic here prefers
to give up rather than guess. See docs/scraper-generator/design-stage2.md.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from typing import Any, Callable, Protocol
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from bs4.element import Tag

from ..utils import is_blocked_url, page_key, site
from .engine import ordinal, pagination_url, run_recipe, RunResult
from .fetch import FetchError, Fetcher, Page, make_fetcher
from .recipe import Pagination, RecipeError, Rule, load_recipe, recipe_to_dict
from .rules import label_field, normalise_href, normalise_text, on_site, select_links

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

# Normalised link texts / labels that mean "the author's own site". When a detail
# page offers several outside sites (author, publisher, ...) only a rule built on
# one of these may pick between them; position or CSS alone never may.
AUTHOR_LINK_WORDS = frozenset({
    "author's website", "author website", "author's site", "author site", "visit the author",
    "visit author's website", "official website", "website", "web site", "author",
    "author's homepage", "homepage",
})
# A single outside link per page does not say whose it is. Without a telling signal nothing is guessed:
# a css rule is accepted only at a place whose class/id says "author" (single-candidate pages only), and
# anything that smells of a publisher, shop, sponsor or agent is never used as a feature.
AUTHOR_CLASS_HINTS = ("author", "byline", "website", "homepage")
NON_AUTHOR_WORDS = ("publisher", "press", "imprint", "buy", "purchase", "order", "shop", "store", "retailer",
                    "distributor", "agent", "agency", "sponsor", "review")
NEXT_TEXTS = frozenset({"next", "next page", "older posts", "older entries"})
ARROW_TEXTS = frozenset({"›", "»"})
PAGE_PARAMS = ("page", "paged", "pg", "p")
OFFSET_PARAMS = ("offset", "start")

MIN_GROUP = 3            # distinct URLs for an item group
MIN_AUTHOR_SITES = 3     # distinct sites for "author links are on this page"
MIN_SAMPLE_AUTHOR_SITES = 5   # the same, when judging sampled pages (a detail page may list 3 outside links)
MAX_LAYERS = 3
MAX_GROUP_TRIES = 3      # item groups tried per level, menu-like ones not counted
MAX_GROUPS_SEEN = 6      # item groups looked at per level
MAX_YEAR_PROBES = 10
MIN_YEAR = 2000
DETAIL_SHARE = 0.6       # share of sampled pages that must have an author link
LISTING_SHARE = 0.8
RULE_COVER = 0.9
RULE_STRAY = 0.1
FEATURES_PER_TYPE = 6
DISCOVER_CONCURRENCY = 3
DISCOVER_DELAY = 0.25
GENERIC_SUBDOMAINS = frozenset({"store", "shop", "news", "blog", "awards"})   # no use as a recipe name
CONTEXT_CHARS = 150      # text around an outside link, for Claude's evidence
MIN_LIST_PAGE_SITES = 10   # distinct sites in one repeated block that make a sampled page an author LIST, not a book page
                           # (a detail page may carry 5 or 6 outside links; a list of winners has far more)
ASK_MAX_PAGES = 5        # sample pages sent to Claude in one question
ASK_MAX_LINKS = 20       # candidate links per page sent to Claude
ASK_MAX_STRUCTURE_LINKS = 60   # internal links of the start page sent to Claude


# ── Result types ──────────────────────────────────────────────────────────────

@dataclass
class Finding:
    """One decision, for the report and recipe["discovery"]["findings"]."""
    step: str
    choice: str
    evidence: str
    confidence: str   # "high" | "medium" | "low"


@dataclass
class Unsettled:
    """A decision the DOM could not make (stage 3 hands these to Claude).

    `candidates` is a list of dicts, each with a "kind":
      "page_links"  (step "extract")   {"kind", "single", "page", "title", "links": [{"url","text","label","signature","context"}]}
      "group"       (step "structure") {"kind", "signature", "template", "size", "in_chrome", "examples", "reason"}
      "budget"      (step "budget")    {"kind", "fetched", "max_fetches"}
      "error"       (step "fetch"/"recipe") {"kind", "reason"}
    """
    step: str
    question: str
    candidates: list[dict] = field(default_factory=list)
    page_urls: list[str] = field(default_factory=list)


@dataclass
class Discovery:
    recipe: dict | None
    findings: list[Finding]
    unsettled: list[Unsettled]
    sample: RunResult | None
    llm: list[dict] = field(default_factory=list)   # one entry per question put to Claude (kind, model, answer, outcome)
    llm_error: str = ""                             # Claude could not be asked at all (bad key, no credit, spend limit)
    pages: list[dict] = field(default_factory=list)  # the sample's extract pages with their candidate links (PR 3.4)


class AskAborted(Exception):
    """Claude cannot be asked at all (bad key, no credit, unknown model, spend limit): stop asking."""


@dataclass
class ExtractAnswer:
    """Claude's labels for an "extract" question. `picks` maps a page URL to the index of the author's link
    in that page's candidate list (-1: none); None when there is no usable answer (`error` says why)."""
    picks: dict[str, int] | None
    reason: str = ""
    error: str = ""


@dataclass
class StructureAnswer:
    """Claude's pick for a "structure" question: the URL of one candidate link (`index` into the list), or
    url None for "none" / no usable answer (`error` says which)."""
    url: str | None
    index: int = -1
    reason: str = ""
    error: str = ""


class Asker(Protocol):
    """What discovery needs from stage 3 (discover_llm.LLMAsker). Claude only labels; this module derives and verifies."""
    model: str

    async def author_links(self, unsettled: Unsettled) -> ExtractAnswer: ...

    async def listing_link(self, unsettled: Unsettled) -> StructureAnswer: ...


# ── Fetching with a cache and a budget ────────────────────────────────────────

class BudgetExceeded(Exception):
    def __init__(self, used: int, maximum: int) -> None:
        super().__init__(f"fetch budget of {maximum} exhausted")
        self.used = used
        self.maximum = maximum


class FetchBudget:
    def __init__(self, maximum: int | None = None) -> None:
        self.maximum = maximum
        self.used = 0


class CachingFetcher:
    """Wraps a fetcher: each URL is fetched once (failures too) and real fetches are counted.

    `close()` does nothing: whoever made the inner fetcher closes it.
    """

    def __init__(self, inner: Fetcher, budget: FetchBudget | None = None) -> None:
        self.inner = inner
        self.budget = budget or FetchBudget()
        self.fetched: list[str] = []
        self._done: dict[str, Page | FetchError] = {}
        self._inflight: dict[str, asyncio.Future] = {}

    async def fetch(self, url: str) -> Page:
        if url not in self._done:
            task = self._inflight.get(url)
            if task is None:
                if self.budget.maximum is not None and self.budget.used >= self.budget.maximum:
                    raise BudgetExceeded(self.budget.used, self.budget.maximum)
                self.budget.used += 1
                self.fetched.append(url)
                task = self._inflight[url] = asyncio.ensure_future(self._load(url))
            await task
        result = self._done[url]
        if isinstance(result, FetchError):
            raise FetchError(result.reason, result.status)
        return result

    async def _load(self, url: str) -> None:
        try:
            self._done[url] = await self.inner.fetch(url)
        except FetchError as exc:
            self._done[url] = exc
        finally:
            self._inflight.pop(url, None)

    async def close(self) -> None:
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class LazyFetcher:
    """Creates the real fetcher on the first fetch (a browser is only started when needed)."""

    def __init__(self, factory: Callable[[], Fetcher]) -> None:
        self._factory = factory
        self._inner: Fetcher | None = None

    async def fetch(self, url: str) -> Page:
        if self._inner is None:
            self._inner = self._factory()
        return await self._inner.fetch(url)

    async def close(self) -> None:
        inner, self._inner = self._inner, None
        if inner is not None:
            await inner.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()


def make_fetchers(browser: bool | None) -> dict[str, Fetcher]:
    """The `fetchers` argument of `discover`. None: requests, and a browser only if needed;
    True: the browser for everything; False: requests only."""
    def real(kind: str) -> Fetcher:
        return make_fetcher(kind, DISCOVER_CONCURRENCY, DISCOVER_DELAY)
    if browser is True:
        return {"browser": real("browser")}
    if browser is False:
        return {"requests": real("requests")}
    return {"requests": real("requests"), "browser": LazyFetcher(lambda: real("browser"))}


# ── Page model ────────────────────────────────────────────────────────────────

_CLASS_OK = re.compile(r"-?[A-Za-z_][A-Za-z_-]*")   # no digits: "post-123" is dropped; odd names omitted


@dataclass(frozen=True)
class Link:
    url: str
    text: str
    wraps_img: bool
    signature: str
    in_chrome_region: bool
    internal: bool
    label: str = ""                      # rules.label_field, external non-blocked links only
    context: str = ""                    # ~CONTEXT_CHARS of text around the link, same links only
    rel: tuple[str, ...] = ()
    chain: tuple[str, ...] = ()          # every ancestor as tag.class tokens, outermost first

    @property
    def key(self) -> str:
        return page_key(self.url)


@dataclass
class PageInfo:
    url: str                              # final URL
    html: str
    links: list[Link]
    anchors: int                          # raw count of a[href]
    text_chars: int
    empty_mount: bool
    title: str = ""                       # the first <h1>, else <title>

    @property
    def key(self) -> str:
        return page_key(self.url)


def _token(tag: Tag) -> str:
    classes = sorted({c for c in (tag.get("class") or []) if _CLASS_OK.fullmatch(c)})
    return tag.name + "".join("." + c for c in classes)


def _chain(anchor: Tag) -> tuple[str, ...]:
    parents = [p for p in anchor.parents if isinstance(p, Tag) and p.name != "[document]"]
    return tuple(_token(p) for p in reversed(parents))


def signature_of(anchor: Tag) -> str:
    """`tag.class > tag.class > tag.class > a`: the anchor's 3 nearest ancestors; a valid CSS selector."""
    return " > ".join(_chain(anchor)[-3:] + ("a",))


def _in_chrome(anchor: Tag) -> bool:
    for parent in anchor.parents:
        if not isinstance(parent, Tag):
            continue
        if parent.name in ("nav", "aside") or parent.get("role") == "navigation":
            return True
        # a <header> or <footer> inside an <article> belongs to the article, not to the site
        if parent.name in ("header", "footer") and not any(
            isinstance(p, Tag) and p.name == "article" for p in parent.parents
        ):
            return True
    return False


def _flat(text: str) -> str:
    return " ".join(text.split())


def link_context(anchor: Tag, width: int = CONTEXT_CHARS) -> str:
    """About `width` characters of page text around the anchor: its paragraph, widened up to 3 levels until it holds some text."""
    own = _flat(anchor.get_text(" "))
    block = anchor
    for _ in range(3):
        parent = block.parent
        if not isinstance(parent, Tag) or parent.name in ("body", "html", "main", "article", "[document]"):
            break
        block = parent
        if len(_flat(block.get_text(" "))) >= width:
            break
    text = _flat(block.get_text(" "))
    if len(text) <= width:
        return text
    at = text.find(own) if own else -1
    start = 0 if at < 0 else max(0, at - max(0, width - len(own)) // 2)
    return text[start:start + width].strip()


def parse_page(page: Page, award_site: str | None = None) -> PageInfo:
    base = page.final_url or page.url
    award = award_site or site(base)
    soup = BeautifulSoup(page.html or "", "html.parser")
    for junk in soup(["script", "style", "noscript", "template"]):
        junk.decompose()
    heading = soup.find("h1")
    title = _flat(heading.get_text(" ")) if heading else ""
    if not title and soup.title is not None:
        title = _flat(soup.title.get_text(" "))
    anchors = soup.find_all("a", href=True)
    mount = soup.find(id=re.compile(r"^(root|app|__next)$"))
    empty_mount = mount is not None and mount.find("a") is None and len(mount.get_text(strip=True)) < 100
    links: list[Link] = []
    for a in anchors:
        url = normalise_href(a["href"], base)
        if url is None:
            continue
        internal = on_site(url, award)
        outside = not (internal or is_blocked_url(url))
        label = label_field(a) if outside else ""
        chain = _chain(a)
        links.append(Link(
            url=url,
            text=" ".join(a.get_text(" ").split()),
            wraps_img=a.find("img") is not None,
            signature=" > ".join(chain[-3:] + ("a",)),
            in_chrome_region=_in_chrome(a),
            internal=internal,
            label=label,
            context=link_context(a) if outside else "",
            rel=tuple(r.lower() for r in (a.get("rel") or [])),
            chain=chain,
        ))
    return PageInfo(base, page.html or "", links, len(anchors), len(soup.get_text(" ", strip=True)), empty_mount, title)


def _looks_unrendered(info: PageInfo) -> bool:
    return info.anchors < 10 or info.text_chars < 200 or info.empty_mount


# ── URL shapes ────────────────────────────────────────────────────────────────

def url_template(url: str) -> str:
    """Path with digit runs as {n} and the last segment as * ("/book/jane-1" -> "/book/*").

    A URL with a query keeps its last segment and appends the parameter names
    ("/product?id=5" -> "/product?id"), so that `?id=` pages stay distinct from "/*".
    """
    parts = urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    query = sorted({k for k, _ in parse_qsl(parts.query, keep_blank_values=True)})
    if not segments:
        return "/" + ("?" + "&".join(query) if query else "")
    if not query:
        segments[-1] = "*"
    template = "/" + "/".join(re.sub(r"\d+", "{n}", s) if s != "*" else s for s in segments)
    return template + ("?" + "&".join(query) if query else "")


def _template_regex(host: str, template: str) -> str:
    """url_regex that matches URLs of `url_template` on `host`."""
    path, _, query = template.partition("?")
    parts = []
    for segment in path.split("/")[1:]:
        if segment == "*":
            parts.append("[^/]+")
        else:
            parts.append("".join(r"\d+" if p == "{n}" else re.escape(p) for p in re.split(r"(\{n\})", segment)))
    body = "".join("/" + p for p in parts)
    head = r"^https?://(www\.)?" + re.escape(host)
    if query:
        return head + body + r"\?(?:[^#]*&)?" + re.escape(query.split("&")[0]) + "="
    return head + body + "/?$"


def _same_page(a: str, b: str) -> bool:
    pa, pb = urlsplit(a), urlsplit(b)
    return (site(a) == site(b) and pa.path.rstrip("/") == pb.path.rstrip("/")
            and sorted(parse_qsl(pa.query, keep_blank_values=True)) == sorted(parse_qsl(pb.query, keep_blank_values=True)))


def _is_paging(url: str, page_url: str) -> bool:
    """A pagination-widget link: /page/N, or a paging parameter on the page's own path."""
    parts = urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    if any(s.lower() in ("page", "pages") and nxt.isdigit() for s, nxt in zip(segments, segments[1:])):
        return True
    if parts.path.rstrip("/") == urlsplit(page_url).path.rstrip("/"):
        names = {k.lower() for k, _ in parse_qsl(parts.query)}
        return bool(names & {*PAGE_PARAMS, *OFFSET_PARAMS})
    return False


def spread(items: list, count: int) -> list:
    """Up to `count` items spread across the list: first, last and evenly between."""
    if len(items) <= count:
        return list(items)
    if count == 1:
        return [items[0]]
    indices = sorted({round(i * (len(items) - 1) / (count - 1)) for i in range(count)})
    return [items[i] for i in indices]


# ── Item groups and outside links ─────────────────────────────────────────────

@dataclass
class Group:
    signature: str
    template: str
    links: list[Link]       # distinct URLs, document order
    chrome: bool

    @property
    def size(self) -> int:
        return len(self.links)


def item_groups(info: PageInfo, exclude: frozenset[str] | set[str] = frozenset(), min_size: int = MIN_GROUP) -> list[Group]:
    """Internal links grouped by (signature, url_template); groups of >= min_size distinct URLs.

    Pagination links, the page itself and `exclude` (page keys) never count.
    Groups outside the site chrome come first, then larger ones.
    """
    buckets: dict[tuple[str, str], dict[str, Link]] = {}
    for link in info.links:
        key = link.key
        if not link.internal or key == info.key or key in exclude or _is_paging(link.url, info.url):
            continue
        if not urlsplit(link.url).path.strip("/") and not urlsplit(link.url).query:
            continue   # the home page
        buckets.setdefault((link.signature, url_template(link.url)), {}).setdefault(key, link)
    groups = []
    for (signature, template), by_key in buckets.items():
        if len(by_key) >= min_size:
            links = list(by_key.values())
            groups.append(Group(signature, template, links, sum(l.in_chrome_region for l in links) * 2 >= len(links)))
    groups.sort(key=lambda g: (g.chrome, -g.size))
    return groups


def group_keys(info: PageInfo, template: str) -> set[str]:
    """Keys of the internal links on `info` with this url_template (the items of the listing)."""
    return {l.key for l in info.links
            if l.internal and l.key != info.key and not _is_paging(l.url, info.url) and url_template(l.url) == template}


@dataclass
class OutsideGroup:
    signature: str
    links: list[Link]      # distinct URLs
    merged: bool = False   # built from several groups whose signatures differ only in some ancestor classes
    shape_key: str = ""    # merged groups: the tag path and direct parent, stable from page to page
    left_out: tuple[str, ...] = ()   # sponsor-like entries beside this group (same shape, a NON_AUTHOR_WORDS class): never taken

    @property
    def sites(self) -> set[str]:
        return {site(l.url) for l in self.links}

    @property
    def shape(self) -> str:
        """What two pages' groups are compared by: the signature, or for a merged group its stable shape."""
        return self.shape_key if self.merged else self.signature


def eligible_outside(link: Link, info: PageInfo) -> bool:
    """An outside link an author extraction could use."""
    return not link.internal and not is_blocked_url(link.url) and link.key != info.key


def outside_groups(info: PageInfo, chrome_keys: set[str] | frozenset[str] = frozenset()) -> list[OutsideGroup]:
    """Outside links not in a chrome region, grouped by signature, most distinct sites first."""
    buckets: dict[str, dict[str, Link]] = {}
    for link in info.links:
        if eligible_outside(link, info) and not link.in_chrome_region and link.key not in chrome_keys:
            buckets.setdefault(link.signature, {}).setdefault(link.key, link)
    groups = [OutsideGroup(sig, list(by_key.values())) for sig, by_key in buckets.items()]
    groups.sort(key=lambda g: -len(g.sites))
    return groups


def _parts(token: str) -> tuple[str, frozenset[str]]:
    tag, *classes = token.split(".")      # tokens are tag + ".class" with classes that have no dot (_CLASS_OK)
    return tag, frozenset(classes)


def _merge_cluster(members: list[tuple[OutsideGroup, list[tuple[str, frozenset[str]]]]]):
    """(merged group or None, groups left out, groups remaining) for exact groups of one cluster.

    The merged token of each ancestor keeps the classes all members share. A member whose dropped classes include
    a NON_AUTHOR_WORDS word is left out (the others may still merge). If the shared selector would still match a
    left-out member, or a differing ancestor keeps no class, nothing is merged.
    """
    members = list(members)
    left_out: list = []
    width = len(members[0][1])
    while True:
        shared = [frozenset.intersection(*[parts[i][1] for _, parts in members]) for i in range(width)]
        bad = [m for m in members if any(_non_author(c) for i in range(width) for c in m[1][i][1] - shared[i])]
        if not bad:
            break
        left_out += bad
        members = [m for m in members if m not in bad]
        if len(members) < 2:
            return None, [g for g, _ in left_out], [g for g, _ in members]
    out, rest = [g for g, _ in left_out], [g for g, _ in members]
    for i in range(width):
        if any(parts[i][1] != shared[i] for _, parts in members) and not shared[i]:
            return None, out, rest            # a differing ancestor with no class in common: nothing to select by
    for _, parts in left_out:
        if all(shared[i] <= parts[i][1] for i in range(width)):
            return None, out, rest            # the selector would take the left-out entries too
    tags = [t for t, _ in members[0][1]]
    signature = " > ".join([t + "".join("." + c for c in sorted(shared[i])) for i, t in enumerate(tags)] + ["a"])
    shape = " > ".join([*tags[:-1], tags[-1] + "".join("." + c for c in sorted(shared[-1])), "a"])
    return OutsideGroup(signature, [], merged=True, shape_key=shape), out, rest


def _grouped(info: PageInfo, chrome_keys: set[str] | frozenset[str] = frozenset()) -> tuple[list[OutsideGroup], list[OutsideGroup]]:
    """(exact groups, exact groups with the split-by-entry-class ones merged), each largest first.

    Exact groups whose signatures have the same tag path and the same, classed direct parent are merged into one group
    with the classes they all share; the rest stay as they are. Entries that look like sponsors are never merged in,
    and are noted on the group beside them (`left_out`).
    """
    exact = outside_groups(info, chrome_keys)
    clusters: dict[tuple, list] = {}
    for g in exact:
        chain = g.links[0].chain[-3:]
        if not chain:
            continue
        parts = [_parts(t) for t in chain]
        if not parts[-1][1]:
            continue               # the direct parent must carry a class
        clusters.setdefault((tuple(t for t, _ in parts), chain[-1]), []).append((g, parts))
    order = {l.key: i for i, l in enumerate(info.links)}
    swap: dict[int, OutsideGroup] = {}      # id of an exact group -> the same group with `left_out`
    absorbed: set[int] = set()
    out: list[OutsideGroup] = []
    for members in clusters.values():
        if len(members) < 2:
            continue
        merged, left, rest = _merge_cluster(members)
        urls = tuple(l.url for g in left for l in g.links)
        if merged is None:
            if urls:
                swap.update({id(g): replace(g, left_out=urls) for g in rest})
            continue
        by_key = {l.key: l for g in rest for l in g.links}
        merged.links = sorted(by_key.values(), key=lambda l: order.get(l.key, 0))
        merged.left_out = urls
        out.append(merged)
        absorbed |= {id(g) for g in rest}
    exact = [swap.get(id(g), g) for g in exact]
    combined = out + [g for g in exact if id(g) not in absorbed]
    combined.sort(key=lambda g: -len(g.sites))
    return exact, combined


def merged_outside_groups(info: PageInfo, chrome_keys: set[str] | frozenset[str] = frozenset()) -> list[OutsideGroup]:
    """The outside groups with those split only by per-entry classes (`award_category-aging`) merged, largest first."""
    return _grouped(info, chrome_keys)[1]


def _clear_best(groups: list[OutsideGroup], min_sites: int) -> OutsideGroup | None:
    if not groups or len(groups[0].sites) < min_sites:
        return None
    if len(groups) > 1 and len(groups[1].sites) >= len(groups[0].sites):
        return None
    return groups[0]


def best_outside_group(info: PageInfo, chrome_keys=frozenset(), min_sites: int = MIN_AUTHOR_SITES) -> OutsideGroup | None:
    """The group of author links on a listing page, if one stands out (>= min_sites sites, strictly the largest).

    When the exact groups give no clear best, or the best has fewer than half the sites of the merged group
    (entries split only by per-entry classes), the merged group is used.
    """
    exact, combined = _grouped(info, chrome_keys)
    best = _clear_best(exact, min_sites)
    merged = _clear_best(combined, min_sites)
    if merged is None or not merged.merged:
        return best
    if best is not None and len(best.sites) * 2 >= len(merged.sites):
        return best
    return merged


# ── Pagination ────────────────────────────────────────────────────────────────

@dataclass
class PagCandidate:
    pagination: dict
    next_url: str          # page 2
    kind: str              # path | query | offset | rel | text | arrow


def pagination_candidates(info: PageInfo) -> list[PagCandidate]:
    """Pagination the page's own links suggest, in the spec's order (a: path, b: query page, c: offset, d: rel=next, e: text)."""
    base = info.url
    internal = [l for l in info.links if l.internal]

    def linked(url: str) -> bool:
        return any(_same_page(l.url, url) for l in internal)

    out: list[PagCandidate] = []
    path_pg = Pagination(type="path", template="{url}page/{n}/")
    url2 = pagination_url(path_pg, base, 1)
    if linked(url2):
        out.append(PagCandidate({"type": "path", "template": "{url}page/{n}/"}, url2, "path"))
    for param in PAGE_PARAMS:
        pg = Pagination(type="query", param=param, start=1, step=1, first_bare=True)
        url2 = pagination_url(pg, base, 1)
        if linked(url2):
            out.append(PagCandidate({"type": "query", "param": param, "start": 1, "step": 1, "first_bare": True}, url2, "query"))
    base_qs = dict(parse_qsl(urlsplit(base).query, keep_blank_values=True))
    for param in OFFSET_PARAMS:
        found = []
        for l in internal:
            parts = urlsplit(l.url)
            qs = dict(parse_qsl(parts.query, keep_blank_values=True))
            if (site(l.url) == site(base) and parts.path.rstrip("/") == urlsplit(base).path.rstrip("/")
                    and qs.get(param, "").isdigit() and int(qs[param]) > 0
                    and all(qs.get(k) == v for k, v in base_qs.items() if k != param)):
                found.append((int(qs[param]), qs))
        if found:
            step, qs = min(found, key=lambda f: f[0])
            extra = {k: v for k, v in qs.items() if k != param and base_qs.get(k) != v}
            # With extra parameters page 0 is fetched with them too (offset=0&limit=100), so that
            # every page is asked the same way; "first_bare" only when there is nothing to add.
            pg = Pagination(type="query", param=param, start=0, step=step,
                            extra=tuple(extra.items()), first_bare=not extra)
            url2 = pagination_url(pg, base, 1)
            if linked(url2):
                spec: dict = {"type": "query", "param": param, "start": 0, "step": step}
                if extra:
                    spec["extra"] = extra
                else:
                    spec["first_bare"] = True
                out.append(PagCandidate(spec, url2, "offset"))
    for l in internal:
        if "next" in l.rel and l.key != info.key:
            out.append(PagCandidate({"type": "next", "rule": {"type": "css", "selector": "a[rel~=next]"}}, l.url, "rel"))
            break
    for l in internal:
        if l.key != info.key and normalise_text(l.text) in NEXT_TEXTS:
            rule = {"type": "link_text", "text": normalise_text(l.text)}
            out.append(PagCandidate({"type": "next", "rule": rule}, l.url, "text"))
            break
    arrows = [l for l in internal if l.text.strip() in ARROW_TEXTS and l.key != info.key]
    if len(arrows) == 1 and _css_valid(arrows[0].signature):
        # symbol-only text cannot be a link_text rule (it normalises to "" and would match every image link)
        out.append(PagCandidate({"type": "next", "rule": {"type": "css", "selector": arrows[0].signature}}, arrows[0].url, "arrow"))
    return out


def _css_valid(selector: str) -> bool:
    try:
        import soupsieve
        soupsieve.compile(selector)
        return True
    except Exception:
        return False


# ── Rules ─────────────────────────────────────────────────────────────────────

def rule_from_dict(d: dict) -> Rule:
    return Rule(
        type=d["type"], scope=d.get("scope"), url_regex=d.get("url_regex"), exclude_regex=d.get("exclude_regex"),
        exclude_urls=tuple(d.get("exclude_urls", ())), text=d.get("text"), match=d.get("match", "exact"),
        label=d.get("label"), selector=d.get("selector"),
    )


def _urlish(text: str) -> bool:
    t = text.strip().lower()
    return t.startswith(("http://", "https://", "www.")) or bool(re.fullmatch(r"[\w.-]+\.[a-z]{2,}(/\S*)?", t))


def common_scope(links: list[Link]) -> str | None:
    """Selector of the lowest classed element that holds all `links` (e.g. "div.grid"), if any."""
    if not links:
        return None
    prefix = list(links[0].chain)
    for link in links[1:]:
        n = 0
        while n < min(len(prefix), len(link.chain)) and prefix[n] == link.chain[n]:
            n += 1
        del prefix[n:]
    for token in reversed(prefix):
        if "." in token:
            return token
    return None


def _variants(rule: dict, scope: str | None, chrome_urls: list[str]) -> list[dict]:
    """The rule plain, then scoped, then each of them with the chrome links excluded."""
    bases = [rule] + ([{**rule, "scope": scope}] if scope else [])
    out = list(bases)
    if chrome_urls:
        out += [{**b, "exclude_urls": chrome_urls} for b in bases]
    return out


def _follow_ok(rule: dict, pages: list[tuple[PageInfo, set[str]]], award: str) -> bool:
    r = rule_from_dict(rule)
    for info, keys in pages:
        selected = {page_key(u) for u in select_links(info.html, info.url, (r,), award) if on_site(u, award)}
        if len(selected & keys) < RULE_COVER * len(keys) or len(selected - keys) > RULE_STRAY * len(selected):
            return False
    return True


def derive_follow(pages: list[tuple[PageInfo, set[str]]], group: Group, award: str) -> tuple[dict, str] | None:
    """A rule selecting >= 90% of the group's URLs and at most 10% others on every listing page.

    `pages`: (listing page, keys of its items). Order: url, wraps_img, css, link_text.
    """
    links = group.links
    host = site(links[0].url)
    shared = Counter(normalise_text(l.text) for l in links if normalise_text(l.text))
    candidates: list[tuple[dict, str]] = [({"type": "url", "url_regex": _template_regex(host, group.template)},
                                           f"URLs of the shape {group.template}")]
    if sum(l.wraps_img for l in links) >= RULE_COVER * len(links):
        candidates.append(({"type": "wraps_img"}, "image links"))
    if _css_valid(group.signature):
        candidates.append(({"type": "css", "selector": group.signature}, f"links at {group.signature}"))
    if shared and shared.most_common(1)[0][1] >= RULE_COVER * len(links):
        text = shared.most_common(1)[0][0]
        candidates.append(({"type": "link_text", "text": text}, f"links with the text '{text}'"))
    scope = common_scope(links)
    for rule, what in candidates:
        for variant in _variants(rule, scope, []):
            if _follow_ok(variant, pages, award):
                return variant, what + (f" inside {variant['scope']}" if "scope" in variant else "")
    return None


def _extract_ok(rule: dict, infos: list[PageInfo], cands: list[list[Link]], award: str) -> bool:
    """Run through rules.py with the engine's extract filtering: exactly the author's site on every page that has one, nothing elsewhere."""
    r = rule_from_dict(rule)
    for info, cand in zip(infos, cands):
        selected = select_links(info.html, info.url, (r,), award, extract=True)
        sites = {site(u) for u in selected}
        want = {site(l.url) for l in cand}
        if not want:
            if selected:
                return False
        elif len(sites) != 1 or not sites <= want:
            return False
    return True


def _non_author(value: str) -> bool:
    return any(word in value.lower() for word in NON_AUTHOR_WORDS)


def derive_extract(
    infos: list[PageInfo], cands: list[list[Link]], chrome_urls: list[str], award: str, *,
    multi: bool, labelled: bool = False,
) -> tuple[dict, str, str] | None:
    """(rule, confidence, evidence) for the author link on detail pages, or None.

    `cands[i]` are page i's outside candidates (chrome removed). `multi`: some page has two or
    more candidate sites. A feature (text, label, signature) containing a NON_AUTHOR_WORDS word is
    never used. By default only telling signals are accepted, in this order:
      link_text / label in AUTHOR_LINK_WORDS (high; medium with `multi`), then, single-candidate
      pages only, a css signature whose classes contain an AUTHOR_CLASS_HINTS word (medium).
    Nothing else: not position, not an arbitrary css selector.
    With `labelled=True` the caller (stage 3) has already said which links are the author's, so
    `cands` must be exactly those links; then any link_text, label or css rule that selects
    exactly them is accepted (css medium, others high), and the last resort is a `url` rule
    with `exclude_urls` (low), whose pages the engine skips as ambiguous if they grow a second site.
    """
    n, with_link = len(infos), sum(bool(c) for c in cands)
    counts = {"text": Counter(), "label": Counter(), "css": Counter()}
    order: dict[str, dict[str, int]] = {k: {} for k in counts}
    for cand in cands:
        seen: set[tuple[str, str]] = set()
        for link in cand:
            text = normalise_text(link.text)
            feats = [("text", text if text and not _urlish(link.text) else ""), ("label", link.label), ("css", link.signature)]
            for kind, value in feats:
                if value and not _non_author(value) and (kind, value) not in seen:
                    seen.add((kind, value))
                    counts[kind][value] += 1
                    order[kind].setdefault(value, len(order[kind]))

    def top(kind: str) -> list[str]:
        values = list(counts[kind])
        if kind != "css" and not labelled:
            values = [v for v in values if v in AUTHOR_LINK_WORDS]
        if kind == "css":
            values = [v for v in values if _css_valid(v) and (labelled or (not multi and any(h in v.lower() for h in AUTHOR_CLASS_HINTS)))]
        return sorted(values, key=lambda v: (-counts[kind][v], order[kind][v]))[:FEATURES_PER_TYPE]

    def tail() -> str:
        return f"; {n - with_link} have none" if with_link < n else ""

    attempts: list[tuple[dict, str, str]] = []
    for text in top("text"):
        attempts.append(({"type": "link_text", "text": text}, "high",
                         f"{counts['text'][text]}/{with_link} sampled author links have the text '{text}'"))
    for label in top("label"):
        attempts.append(({"type": "label", "label": label}, "high",
                         f"{counts['label'][label]}/{with_link} sampled author links follow the label '{label}'"))
    for sig in top("css"):
        attempts.append(({"type": "css", "selector": sig}, "medium",
                         f"{counts['css'][sig]}/{with_link} sampled author links sit at {sig}"))
    for rule, confidence, evidence in attempts:
        for variant in _variants(rule, None, chrome_urls):
            if _extract_ok(variant, infos, cands, award):
                if multi and not labelled:
                    confidence = "medium"
                    evidence += "; pages also link to other sites, the text/label tells them apart"
                return variant, confidence, f"{evidence} (all {n} sampled pages checked{tail()})"
    if labelled:
        rule = {"type": "url", **({"exclude_urls": chrome_urls} if chrome_urls else {})}
        if _extract_ok(rule, infos, cands, award):
            return rule, "low", f"every sampled page has only the author's link once chrome is excluded (all {n} sampled pages checked{tail()})"
    return None


def derive_many(pages: list[tuple[PageInfo, set[str]]], group: OutsideGroup, chrome_urls: list[str], award: str,
                keep: set[str] | None = None, reject: set[str] | None = None) -> tuple[dict, str] | None:
    """Rule for a listing page that holds the author links itself (per_page "many").

    Selects >= 90% of the group's links and at most 10% other links on every page.
    Order: wraps_img, css, link_text, url; each plain, scoped by the group's
    common ancestor, then with the chrome links excluded.

    With `keep` and/or `reject` (page keys of links the user confirmed or turned down) a rule must also
    select every `keep` link that is on a page, and none of the `reject` links.
    """
    keep, reject = keep or set(), reject or set()
    links = group.links
    shared = Counter(normalise_text(l.text) for l in links if normalise_text(l.text) and not _urlish(l.text))
    candidates: list[tuple[dict, str]] = []
    if sum(l.wraps_img for l in links) >= RULE_COVER * len(links):
        candidates.append(({"type": "wraps_img"}, "image links"))
    if _css_valid(group.signature):
        candidates.append(({"type": "css", "selector": group.signature}, f"links at {group.signature}"))
    if shared and shared.most_common(1)[0][1] >= RULE_COVER * len(links):
        text = shared.most_common(1)[0][0]
        candidates.append(({"type": "link_text", "text": text}, f"links with the text '{text}'"))
    candidates.append(({"type": "url"}, "outside links"))
    scope = common_scope(links)
    for rule, what in candidates:
        for variant in _variants(rule, scope, chrome_urls):
            r = rule_from_dict(variant)
            ok = True
            for info, keys in pages:
                selected = {page_key(u) for u in select_links(info.html, info.url, (r,), award, extract=True)}
                if len(selected & keys) < RULE_COVER * len(keys) or len(selected - keys) > RULE_STRAY * len(selected):
                    ok = False
                    break
                if selected & reject or not (keep & {l.key for l in info.links}) <= selected:
                    ok = False
                    break
            if ok:
                where = f" inside {variant['scope']}" if "scope" in variant else ""
                return variant, what + where
    return None


# ── Seeds: year and ordinal templates ─────────────────────────────────────────

@dataclass
class _Token:
    kind: str            # "year" | "ordinal"
    var: str             # variable name in the recipe
    value: int
    template: str        # the seed URL with {var} in place of the token
    path_re: re.Pattern  # matches a sibling's path; group 1 is the number

    def render(self, n: int) -> str:
        return self.template.replace("{" + self.var + "}", ordinal(n) if self.kind == "ordinal" else str(n))


_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_ORDINAL_RE = re.compile(r"(?<![\d])(\d{1,3})(st|nd|rd|th)(?![A-Za-z])")


def find_token(url: str, today: date | None = None) -> _Token | None:
    """The year (or, failing that, the ordinal) in the URL path that a template could vary."""
    today = today or date.today()
    parts = urlsplit(url)
    for m in _YEAR_RE.finditer(parts.path):
        if MIN_YEAR <= int(m.group(1)) <= today.year + 1:
            return _make_token("year", "year", parts, m, int(m.group(1)), r"((?:19|20)\d{2})")
    for m in _ORDINAL_RE.finditer(parts.path):
        if ordinal(int(m.group(1))) == m.group(0):
            return _make_token("ordinal", "edition", parts, m, int(m.group(1)), r"(\d{1,3})(?:st|nd|rd|th)")
    return None


def _make_token(kind, var, parts, m, value, number_re) -> _Token:
    pre, post = parts.path[:m.start()], parts.path[m.end():]
    template = urlunsplit((parts.scheme, parts.netloc, pre + "{" + var + "}" + post, parts.query, ""))
    regex = re.compile(re.escape(pre) + number_re + re.escape(post.rstrip("/")) + "/?")
    return _Token(kind, var, value, template, regex)


def sibling_values(info: PageInfo, token: _Token, seed_url: str, today: date | None = None) -> list[int]:
    """Other years/ordinals that the page links to with exactly the seed's URL shape."""
    today = today or date.today()
    seed = urlsplit(seed_url)
    found: set[int] = set()
    for link in info.links:
        if not link.internal:
            continue
        parts = urlsplit(link.url)
        if site(link.url) != site(seed_url) or parts.query != seed.query:
            continue
        m = token.path_re.fullmatch(parts.path)
        if not m:
            continue
        n = int(m.group(1))
        if n != token.value and (token.kind == "ordinal" and n >= 1 or MIN_YEAR <= n <= today.year + 1):
            if token.kind == "ordinal" and ordinal(n) not in parts.path:
                continue
            found.add(n)
    return sorted(found)


def second_token(info: PageInfo, token: _Token, seed_url: str) -> list[str]:
    """Path segments of links that differ from the seed's in a word next to the year/ordinal (spring vs fall)."""
    seed_path = urlsplit(seed_url).path
    pre = token.template.split("{" + token.var + "}")[0]
    seg_index = urlsplit(pre).path.count("/") - 1
    seed_segments = seed_path.strip("/").split("/")
    if not 0 <= seg_index < len(seed_segments):
        return []
    seed_words = re.split(r"[-_]", seed_segments[seg_index])
    others = []
    for link in info.links:
        if not link.internal or site(link.url) != site(seed_url):
            continue
        segments = urlsplit(link.url).path.strip("/").split("/")
        if len(segments) != len(seed_segments) or segments[:seg_index] != seed_segments[:seg_index]:
            continue
        words = re.split(r"[-_]", segments[seg_index])
        if len(words) == len(seed_words) and words != seed_words and any(
            w != s and not w.isdigit() and not s.isdigit() for w, s in zip(words, seed_words)
        ):
            others.append(segments[seg_index])
    return sorted(set(others))


# ── Plans ─────────────────────────────────────────────────────────────────────

@dataclass
class _Plan:
    layers: list[dict]
    extract: dict
    findings: list[Finding]
    shape: tuple = ()     # ("items", template) | ("authors",): what a sibling year's page should look like


@dataclass
class _Stop:
    """A decision the DOM cannot make: do not try other groups."""
    unsettled: Unsettled


def sample_chrome(infos: list[PageInfo]) -> set[str]:
    """Keys of outside links that are site chrome: on >= 2 sampled pages and in a chrome region (nav, header,
    footer, aside) every time, or on ALL pages (>= 3 of them). An author with several sampled books, or a
    publisher shown on two of five pages in the main content, stays a candidate."""
    pages: dict[str, int] = Counter()
    only_chrome: dict[str, bool] = {}
    for info in infos:
        here: dict[str, bool] = {}
        for l in info.links:
            if not l.internal:
                here[l.key] = here.get(l.key, True) and l.in_chrome_region
        for key, in_chrome in here.items():
            pages[key] += 1
            only_chrome[key] = only_chrome.get(key, True) and in_chrome
    n = len(infos)
    return {k for k, c in pages.items() if (c >= 2 and only_chrome[k]) or (n >= 3 and c == n)}


def _author_worded(link: Link) -> bool:
    return link.label in AUTHOR_LINK_WORDS or normalise_text(link.text) in AUTHOR_LINK_WORDS


def page_candidates(info: PageInfo, chrome_keys) -> list[Link]:
    """The outside links of a page that an author extraction could use: eligible, not site chrome, one per URL,
    preferring the occurrence worded like an author link. In page order. Not capped."""
    unique: dict[str, Link] = {}
    for l in info.links:
        # one entry per URL: the first occurrence, unless a later one is the one that says "author's website"
        if eligible_outside(l, info) and l.key not in chrome_keys and (
                l.key not in unique or (_author_worded(l) and not _author_worded(unique[l.key]))):
            unique[l.key] = l
    return list(unique.values())


def _link_dict(link: Link) -> dict:
    return {"url": link.url, "text": link.text, "label": link.label, "signature": link.signature, "context": link.context}


class _Discoverer:
    def __init__(self, url, fetchers, name, max_samples, max_fetches, progress, asker: Asker | None = None):
        self.url = url
        self.asker = asker
        self.asked: set[str] = set()                # kinds already put to Claude: at most one question of each per run
        self.llm_log: list[dict] = []
        self.llm_error = ""
        self.restarted = False
        self.start_url = url
        self.structure_asked = 0                    # structure questions put to the asker in this run
        self._visited: set[str] = set()             # page keys of the start pages used so far
        self._root: tuple[Unsettled, PageInfo] | None = None   # the start page's structure question, if it ended there
        self.name = name
        self.max_samples = max(max_samples, 3)
        self.run_samples = max_samples
        self.progress = progress
        self.budget = FetchBudget(max_fetches)
        self.caches = {kind: CachingFetcher(f, self.budget) for kind, f in fetchers.items()}
        self.cache: CachingFetcher = next(iter(self.caches.values()))
        self.kind = "requests"
        self.findings: list[Finding] = []
        self.unsettled: list[Unsettled] = []
        self.award = ""
        self.year_keys: set[str] = set()
        self.notes: list[dict] = []     # groups tried that did not classify, with the reason

    # fetching

    async def _info(self, url: str) -> PageInfo | None:
        try:
            return parse_page(await self.cache.fetch(url), self.award)
        except FetchError as exc:
            logger.info("discover: %s: %s", url, exc.reason)
            return None

    async def _infos(self, urls: list[str]) -> list[PageInfo]:
        results = await asyncio.gather(*(self._info(u) for u in urls), return_exceptions=True)
        for r in results:
            if isinstance(r, BaseException):
                raise r
        return [r for r in results if r is not None]

    # entry

    async def run(self) -> Discovery:
        try:
            result = await self._run()
        except BudgetExceeded as exc:
            self.unsettled.append(Unsettled(
                "budget",
                f"Discovery used its {exc.maximum} fetches without settling the structure; raise the budget or hand over the pages seen so far.",
                [{"kind": "budget", "fetched": exc.used, "max_fetches": exc.maximum}], [self.url],
            ))
            result = Discovery(None, self.findings, self.unsettled, None)
        result.llm, result.llm_error = self.llm_log, self.llm_error
        return result

    async def _run(self) -> Discovery:
        result = await self._attempt()
        limit = max(1, getattr(self.asker, "structure_questions", 1))
        self._visited = {page_key(self.url)}
        while True:
            root, self._root = self._root, None
            if result.recipe is not None or root is None or self.asker is None or self.structure_asked >= limit:
                return result
            target = await self._ask_structure(*root)
            if target is None:
                return result
            # The chosen page may hold the list: start again from there. When it is an overview page
            # that has no list either, its own structure question is asked next (up to `limit`).
            self.unsettled.remove(root[0])
            self.restarted = True
            self._visited.add(page_key(target))
            self.url, self.notes = target, []
            result = await self._attempt()

    async def _attempt(self) -> Discovery:
        info = await self._start()
        if info is None:
            return Discovery(None, self.findings, self.unsettled, None)
        self.award = site(info.url)
        token = find_token(self.url)
        if token:
            self.year_keys = {page_key(token.render(n)) for n in sibling_values(info, token, self.url)}
            self.year_keys |= {l.key for l in info.links if l.internal and token.path_re.fullmatch(urlsplit(l.url).path)}
        self.progress("Looking for the structure of the site ...")
        plan = await self._plan_level(info, [], 0, frozenset({info.key}), frozenset(), None, allow_many=True)
        if isinstance(plan, _Stop):
            self.unsettled.append(plan.unsettled)
            return Discovery(None, self.findings, self.unsettled, None)
        if plan is None:
            unsettled = self._structure_unsettled(info)
            self.unsettled.append(unsettled)
            self._root = (unsettled, info)
            return Discovery(None, self.findings, self.unsettled, None)
        self.findings.extend(plan.findings)
        seeds = await self._seeds(info, plan, token)
        parts = urlsplit(info.url)
        data = {
            "name": self.name, "site": f"{parts.scheme}://{parts.netloc}", "fetcher": self.kind,
            "seeds": seeds, "layers": plan.layers, "extract": plan.extract,
        }
        try:
            recipe = load_recipe(data)
        except RecipeError as exc:   # a discovery bug: report it instead of crashing
            self.unsettled.append(Unsettled("recipe", f"The proposed recipe is invalid: {exc}", [{"kind": "error", "reason": str(exc)}], [self.url]))
            return Discovery(None, self.findings, self.unsettled, None)
        self.progress("Trying the recipe on a sample ...")
        result = await run_recipe(recipe, self.cache, sample=self.run_samples, progress=lambda _line: None)
        self._judge_sample(result)
        out = recipe_to_dict(recipe)
        out["discovery"] = {
            "seed_url": self.url, "date": date.today().isoformat(), "fetcher": self.kind,
            "findings": [asdict(f) for f in self.findings],
            "sample": {
                "rows": len(result.rows), "pages_fetched": result.pages_fetched, "pages_failed": len(result.failed),
                "no_match": len(result.no_match), "ambiguous": len(result.ambiguous),
            },
            "llm_used": bool(self.llm_log),
        }
        if self.llm_log:
            out["discovery"]["llm_model"] = self.llm_log[0]["model"]
            out["discovery"]["llm_questions"] = self.llm_log
        if self.restarted:
            out["discovery"]["start_url"] = self.start_url
        load_recipe(out)
        pages = await sample_pages(out, result, self.cache, self.award)
        return Discovery(out, self.findings, self.unsettled, result, pages=pages)

    def _judge_sample(self, result: RunResult) -> None:
        if not result.rows:
            self.findings.append(Finding("verify", "the sample run found no author URLs",
                                         f"{result.pages_fetched} pages fetched, {len(result.failed)} failed, "
                                         f"{len(result.no_match)} without a match, {len(result.ambiguous)} ambiguous", "low"))
            return
        if result.ambiguous:
            self.findings.append(Finding("verify", f"{len(result.ambiguous)} sampled pages offered several sites and were skipped",
                                         "; ".join(f"{u} -> {', '.join(s)}" for u, s in result.ambiguous[:3]), "medium"))
        self.findings.append(Finding("verify", f"the sample run found {len(result.rows)} author URLs",
                                     f"{result.pages_fetched} pages fetched, {len(result.failed)} failed, {len(result.no_match)} without a match", "high"))

    # step 1

    async def _start(self) -> PageInfo | None:
        req, br = self.caches.get("requests"), self.caches.get("browser")
        first = "requests" if req else "browser"
        self.cache = self.caches[first]
        self.kind = first
        page = error = None
        try:
            page = await self.cache.fetch(self.url)
        except FetchError as exc:
            error = exc
        if page is None:
            if first == "requests" and br:
                try:
                    page = await br.fetch(self.url)
                    self.cache, self.kind = br, "browser"
                    self.findings.append(Finding("fetcher", "fetch with the browser",
                                                 f"plain requests failed ({error.reason}); the browser loaded the page", "medium"))
                except FetchError as exc:
                    error = exc
            if page is None:
                self.unsettled.append(Unsettled("fetch", f"The start page could not be fetched: {error.reason}",
                                                [{"kind": "error", "reason": error.reason}], [self.url]))
                return None
            return parse_page(page)
        info = parse_page(page)
        if first == "browser":
            self.findings.append(Finding("fetcher", "fetch with the browser", "only the browser fetcher was available or requested", "high"))
            return info
        if br and _looks_unrendered(info):
            try:
                bpage = await br.fetch(self.url)
            except FetchError:
                bpage = None
            if bpage is not None:
                binfo = parse_page(bpage)
                if binfo.anchors >= 10 and binfo.anchors >= 2 * info.anchors:
                    self.cache, self.kind = br, "browser"
                    self.findings.append(Finding("fetcher", "fetch with the browser",
                                                 f"plain requests saw {info.anchors} links and {info.text_chars} characters of text; the browser saw {binfo.anchors} links", "high"))
                    return binfo
        self.findings.append(Finding("fetcher", "fetch with plain requests",
                                     f"the page has {info.anchors} links and {info.text_chars} characters of text", "high"))
        return info

    # steps 2-7

    async def _plan_level(self, info, peers, depth, exclude, tpl_excl, prefer_template, *, allow_many):
        """A plan for the listing page `info` (a representative; `peers` are other pages at this level)."""
        exclude = exclude | self.year_keys
        groups = item_groups(info, exclude)
        if prefer_template:
            groups = [g for g in groups if g.template == prefer_template]
        ext = None
        if allow_many:
            ext = await self._page_outside(info)
        attempts: list[str] = ["groups"]
        if ext:
            best = None
            for g in [g for g in groups if not g.chrome][:MAX_GROUPS_SEEN]:
                if not await self._menu_like(g):
                    best = g
                    break
            attempts = ["groups", "many"] if best and best.size > len(ext[0].sites) else ["many", "groups"]
        menus: list[Group] = []       # deferred: tried only when nothing else yields a plan
        for attempt in attempts:
            if attempt == "many":
                plan = await self._many_plan(info, peers, ext[0], ext[1], depth)
            else:
                plan, tried = None, 0
                for g in groups[:MAX_GROUPS_SEEN]:
                    if await self._menu_like(g):
                        menus.append(g)
                        continue
                    plan = await self._try_group(g, info, peers, depth, exclude, tpl_excl)
                    tried += 1
                    if plan is not None or tried == MAX_GROUP_TRIES:
                        break
            if plan is not None:
                return plan
        for g in menus:
            plan = await self._try_group(g, info, peers, depth, exclude, tpl_excl)
            if plan is not None:
                return plan
        return None

    async def _menu_like(self, g: Group) -> bool:
        """Whether the group's own members mostly link to the whole group again (a site menu or category sidebar)."""
        # the same sample as _classify, so nothing is fetched twice
        infos = await self._infos(spread([l.url for l in g.links], self.max_samples))
        if len(infos) < 3:
            return False
        keys = {l.key for l in g.links}
        hits = sum(len(keys & {l.key for l in i.links if l.internal}) >= RULE_COVER * len(keys) for i in infos)
        return hits >= LISTING_SHARE * len(infos)

    async def _page_outside(self, info: PageInfo):
        """(author-link group, chrome urls) when the listing page holds author links itself, else None.

        Links also found on other pages of the site (sponsors repeated everywhere) are chrome.
        """
        groups = merged_outside_groups(info)
        if not groups or len(groups[0].sites) < MIN_AUTHOR_SITES:
            return None
        probes = []
        for l in info.links:
            if l.internal and l.in_chrome_region and l.key != info.key and l.url not in probes and not _is_paging(l.url, info.url):
                probes.append(l.url)
        chrome: dict[str, str] = {}
        for other in await self._infos(probes[:2]):
            for l in other.links:
                if not l.internal:
                    chrome[l.key] = l.url
        group = best_outside_group(info, set(chrome))
        return (group, sorted(chrome.values())) if group else None

    async def _try_group(self, g: Group, info, peers, depth, exclude, tpl_excl):
        sub = await self._classify(g, info, depth, exclude, tpl_excl)
        if sub is None or isinstance(sub, _Stop):
            return sub
        pages = [(p, group_keys(p, g.template)) for p in [info, *peers]]
        pages = [(p, k) for p, k in pages if k]
        follow = derive_follow(pages, g, self.award)
        if follow is None:
            self.notes.append(self._note(g, "no follow rule selects this group cleanly (>= 90% of it, <= 10% other links)"))
            return None
        rule, what = follow
        pagination, pag_findings = await self._pagination(
            info, lambda i, t=g.template: group_keys(i, t), f"layer {depth + 1} pagination")
        layer = {"follow": rule}
        if pagination["type"] != "none":
            layer["pagination"] = pagination
        behind = "detail pages" if not sub.layers else "listing pages"
        finding = Finding(f"layer {depth + 1}", f"follow {what} ({g.size} on the page)",
                          f"{g.size} links of the shape {g.template} at {g.signature}; sampled pages behind them are {behind}",
                          "high" if rule["type"] == "url" else "medium")
        return _Plan([layer, *sub.layers], sub.extract, [finding, *pag_findings, *sub.findings], ("items", g.template))

    def _note(self, g: Group, reason: str) -> dict:
        return {"kind": "group", "signature": g.signature, "template": g.template, "size": g.size,
                "in_chrome": g.chrome, "examples": [l.url for l in g.links[:3]], "reason": reason}

    async def _classify(self, g: Group, info: PageInfo, depth, exclude, tpl_excl):
        """Sample the group's members and decide what they are: detail pages, author-link lists or listings."""
        members = spread([l.url for l in g.links], self.max_samples)
        infos = await self._infos(members)
        n = len(infos)
        if n < 3:
            self.notes.append(self._note(g, f"only {n} of {len(members)} sampled pages could be fetched"))
            return None
        award = self.award
        chrome = sample_chrome(infos)
        chrome_urls = sorted({l.url for i in infos for l in i.links if l.key in chrome and not l.internal})
        cands = [page_candidates(i, chrome) for i in infos]
        sites = [{site(l.url) for l in c} for c in cands]
        n_single = sum(len(s) == 1 for s in sites)
        n_multi = sum(len(s) >= 2 for s in sites)
        n_with = n_single + n_multi

        # listing evidence: a non-chrome item group with the same shape on most samples, not seen elsewhere
        parent = {l.key for l in info.links if l.internal}
        internal_seen = Counter(k for i in infos for k in {l.key for l in i.links if l.internal})
        sample_exclude = frozenset(exclude | parent | {k for k, c in internal_seen.items() if c >= 2})
        tpl_excl = frozenset(tpl_excl | {g.template})
        per_sample = [[x for x in item_groups(i, sample_exclude) if not x.chrome and x.template not in tpl_excl] for i in infos]
        need = math.ceil(LISTING_SHARE * n)
        tpl_count = Counter(t for groups in per_sample for t in {x.template for x in groups})
        listing_t = None
        if tpl_count and depth + 1 < MAX_LAYERS:
            best_t, c = max(tpl_count.items(), key=lambda kv: (kv[1], sum(x.size for gs in per_sample for x in gs if x.template == kv[0])))
            if c >= need:
                listing_t = best_t

        detail_ok = n_multi == 0 and n_single >= DETAIL_SHARE * n
        many_group = None
        if n_multi:
            owned = [best_outside_group(i, chrome, MIN_SAMPLE_AUTHOR_SITES) for i in infos]
            if sum(o is not None for o in owned) >= need and len({o.shape for o in owned if o}) == 1:
                many_group = owned

        if detail_ok and listing_t:
            return _Stop(Unsettled(
                "structure",
                f"The pages behind {g.template} link to one outside site each, but also hold a list of {listing_t} pages: are they detail pages or listings?",
                [self._note(g, "pages look like detail pages (one outside link) and like listings (a list of internal links)")],
                [i.url for i in infos]))
        if detail_ok:
            found = derive_extract(infos, cands, chrome_urls, award, multi=False)
            if found is None:   # one outside link per page does not say whose it is
                return await self._settle_extract(infos, cands, chrome_urls, single=True)
            return self._detail_plan(found, infos, n_single, n)
        if many_group:
            rep_idx = next(i for i, o in enumerate(many_group) if o)
            rep_listing = max((x.size for x in per_sample[rep_idx] if x.template == listing_t), default=0) if listing_t else 0
            if len(many_group[rep_idx].sites) >= rep_listing:   # a bigger internal list wins: it is the listing
                others = [i for idx, i in enumerate(infos) if idx != rep_idx and many_group[idx]]
                plan = await self._many_plan(infos[rep_idx], others, many_group[rep_idx], chrome_urls, depth + 1)
                if plan is not None:
                    return plan
        if listing_t:
            rep_idx = next(i for i, gs in enumerate(per_sample) if any(x.template == listing_t for x in gs))
            peers = [i for idx, (i, gs) in enumerate(zip(infos, per_sample)) if idx != rep_idx and any(x.template == listing_t for x in gs)]
            return await self._plan_level(infos[rep_idx], peers, depth + 1, sample_exclude | {info.key}, tpl_excl, listing_t, allow_many=False)
        if n_multi and n_with >= DETAIL_SHARE * n:
            found = derive_extract(infos, cands, chrome_urls, award, multi=True)
            if found is not None:
                return self._detail_plan(found, infos, n_single, n)
            lists = [(i, best_outside_group(i, chrome, MIN_LIST_PAGE_SITES)) for i in infos]
            lists = [(i, o) for i, o in lists if o]
            if lists:   # a menu of lists and other pages, not book pages: ask which link leads to the list instead
                i, o = max(lists, key=lambda t: len(t[1].sites))
                self.notes.append(self._note(g, f"the sampled pages are not all book pages: {i.url} holds a list of "
                                                f"{len(o.sites)} sites, so the question is which link leads to the list"))
                return None
            return await self._settle_extract(infos, cands, chrome_urls, single=False)
        self.notes.append(self._note(g, f"{n_with} of {n} sampled pages have an outside link and the pages are not listings"))
        return None

    @staticmethod
    def _extract_unsettled(infos, cands, *, single: bool) -> Unsettled:
        return Unsettled(
            "extract", "Which link on these pages is the author's own website?",
            [{"kind": "page_links", "single": single, "page": i.url, "title": i.title, "links": [_link_dict(l) for l in c]}
             for i, c in zip(infos, cands)],
            [i.url for i in infos])

    def _detail_plan(self, found, infos, n_single, n) -> _Plan:
        rule, confidence, evidence = found
        finding = Finding("extract", f"the author link is selected by {_describe_rule(rule)}",
                          f"{n_single}/{n} sampled pages have exactly one outside link; {evidence}", confidence)
        return _Plan([], {"per_page": "one", "rule": rule}, [finding], ("items",))

    async def _many_plan(self, info, peers, group: OutsideGroup, chrome_urls, depth) -> _Plan | None:
        pages = [(info, {l.key for l in group.links})]
        left_out = set(group.left_out)
        for p in peers:
            og = best_outside_group(p, {page_key(u) for u in chrome_urls}, MIN_AUTHOR_SITES)
            if og:
                pages.append((p, {l.key for l in og.links}))
                left_out |= set(og.left_out)
        # sponsor-like entries beside the list are excluded by address, and no rule may select them
        chrome_urls = sorted(set(chrome_urls) | left_out)
        found = derive_many(pages, group, chrome_urls, self.award, reject={page_key(u) for u in left_out} or None)
        if found is None:
            self.notes.append({"kind": "group", "signature": group.signature, "template": "(outside links)", "size": len(group.links),
                               "in_chrome": False, "examples": [l.url for l in group.links[:3]],
                               "reason": "author links are on the page but no rule selects them cleanly"})
            return None
        rule, what = found
        rule_obj = rule_from_dict(rule)
        pagination, pag_findings = await self._pagination(
            info,
            lambda i: {page_key(u) for u in select_links(i.html, i.url, (rule_obj,), self.award, extract=True)},
            "extract pagination")
        extract: dict = {"per_page": "many", "rule": rule}
        if pagination["type"] != "none":
            extract["pagination"] = pagination
        finding = Finding("extract", f"the listing holds the author links itself: {what}",
                          f"{len(group.links)} links to {len(group.sites)} different sites outside the site chrome ({group.signature})", "medium")
        return _Plan([], extract, [finding, *pag_findings], ("authors",))

    async def _pagination(self, info: PageInfo, items_of, step: str) -> tuple[dict, list[Finding]]:
        """The first candidate whose page 2 has items not on page 1; else the first candidate, low confidence."""
        candidates = pagination_candidates(info)
        if not candidates:
            return {"type": "none"}, [Finding(step, "no pagination", "no link to a second page was found", "medium")]
        before = items_of(info)
        for cand in candidates:
            page2 = await self._info(cand.next_url)
            if page2 is None or not (items_of(page2) - before):
                continue
            if cand.pagination["type"] == "next" and not self._next_ok(cand, page2, info):
                continue
            conf = "medium" if cand.pagination["type"] == "next" else "high"
            return cand.pagination, [Finding(step, f"{_describe_pagination(cand.pagination)}",
                                             f"page 2 ({cand.next_url}) has {len(items_of(page2) - before)} items not on page 1", conf)]
        first = candidates[0]
        return first.pagination, [Finding(step, f"{_describe_pagination(first.pagination)} (unverified)",
                                          f"a link to {first.next_url} suggests it, but that page has no new items", "low")]

    def _next_ok(self, cand: PagCandidate, page2: PageInfo, info: PageInfo) -> bool:
        """The next-link rule, applied on page 2, must not lead back."""
        rule = rule_from_dict(cand.pagination["rule"])
        links = [u for u in select_links(page2.html, page2.url, (rule,), self.award) if on_site(u, self.award)]
        return not links or page_key(links[0]) not in {info.key, page2.key}

    def _structure_unsettled(self, info: PageInfo) -> Unsettled:
        if not self.notes:
            for g in item_groups(info, self.year_keys | {info.key})[:3]:
                self.notes.append(self._note(g, "not tried"))
        return Unsettled(
            "structure",
            "Which links on this page lead to the author pages (or to the listings that do), and how do those pages show the author's website?",
            self.notes[:5], [info.url])

    # Claude (stage 3): it labels, this module derives and verifies

    def _record(self, kind: str, answer: dict, outcome: str, reason: str = "", error: str = "") -> None:
        entry = {"kind": kind, "model": self.asker.model, "answer": answer, "reason": reason, "outcome": outcome}
        if error:
            entry["error"] = error
        self.llm_log.append(entry)

    def _down(self, kind: str, exc: AskAborted) -> None:
        """Claude cannot be asked at all: say so, and ask nothing more."""
        self.llm_error = str(exc)
        self._record(kind, {}, "Claude could not be asked", error=str(exc))
        logger.warning("discover: Claude could not be asked: %s", exc)
        self.asked |= {"extract", "structure"}

    def _who(self) -> str:
        """Who answered the questions: "Claude" (the command line) or "you" (the window)."""
        return getattr(self.asker, "answerer", "Claude")

    async def _settle_extract(self, infos, cands, chrome_urls, *, single: bool) -> _Plan | _Stop:
        """The author link cannot be told from the DOM. Ask Claude to label it on each sampled page (once per run);
        its labels must still yield a rule that selects exactly those links and nothing on pages it labelled none."""
        unsettled = self._extract_unsettled(infos, cands, single=single)
        if self.asker is None or "extract" in self.asked:
            return _Stop(unsettled)
        self.asked.add("extract")
        keep, seen = [], set()
        for k in spread(list(range(len(infos))), ASK_MAX_PAGES):
            if infos[k].url not in seen:
                seen.add(infos[k].url)
                keep.append(k)
        shown = [cands[k][:ASK_MAX_LINKS] for k in keep]
        asked = replace(unsettled, candidates=[
            {**unsettled.candidates[k], "links": unsettled.candidates[k]["links"][:ASK_MAX_LINKS]} for k in keep])
        try:
            answer = await self.asker.author_links(asked)
        except AskAborted as exc:
            self._down("extract", exc)
            return _Stop(unsettled)
        pages = [infos[k].url for k in keep]
        picks = answer.picks
        if picks is None or set(picks) - set(pages) or any(not -1 <= i < len(c) for i, c in zip((picks.get(u, -1) for u in pages), shown)):
            self._record("extract", {}, f"no usable answer: {answer.error or 'invalid labels'}", answer.reason, answer.error)
            return _Stop(unsettled)
        labelled = [[c[picks[u]]] if picks.get(u, -1) >= 0 else [] for u, c in zip(pages, shown)]
        record = {u: (c[picks[u]].url if picks.get(u, -1) >= 0 else None) for u, c in zip(pages, shown)}
        got = sum(bool(l) for l in labelled)
        who = self._who()
        user = who != "Claude"
        if got < max(2, math.ceil(DETAIL_SHARE * len(pages))):
            self._record("extract", record, f"not used: {who} found the author's link on only {got} of {len(pages)} pages", answer.reason)
            return _Stop(unsettled)
        found = derive_extract([infos[k] for k in keep], labelled, chrome_urls, self.award, multi=not single, labelled=True)
        if found is None:
            self._record("extract", record, f"not used: no rule selects exactly the links {who} labelled", answer.reason)
            return _Stop(unsettled)
        rule, confidence, evidence = found
        self._record("extract", record, f"used: {_describe_rule(rule)}", answer.reason)
        finding = Finding("claude", f"the author link is selected by {_describe_rule(rule)}",
                          f"{'You' if user else 'Claude'} labelled the author's link on {got}/{len(pages)} sampled pages ({answer.reason or 'no reason given'}); "
                          f"derived and checked here: {evidence}", "low" if confidence == "low" else "medium")
        return _Plan([], {"per_page": "one", "rule": rule}, [finding], ("items",))

    async def _ask_structure(self, unsettled: Unsettled, info: PageInfo) -> str | None:
        """The start page holds no list the DOM can see. Ask which of its internal links leads to one.
        Claude is asked once per run; the user (WindowAsker.structure_questions) up to 3 times, each time on
        the page the last answer led to, never offering a start page already used. Returns the URL to start
        again from, or None."""
        if "structure" in self.asked and getattr(self.asker, "structure_questions", 1) <= 1:
            return None
        self.asked.add("structure")
        links: dict[str, Link] = {}
        for l in info.links:
            if l.internal and l.key != info.key and l.key not in self._visited and (l.key not in links or (not links[l.key].text and l.text)):
                links[l.key] = l
        offered = list(links.values())
        if self.structure_asked:
            # An overview page: its own links are what is new, though they often repeat in the menu.
            # A link is the page's own if ANY occurrence is outside a chrome region; those come first,
            # in the order of that occurrence, shown as that occurrence.
            own: dict[str, Link] = {}
            for l in info.links:
                if l.internal and l.key in links and not l.in_chrome_region and (l.key not in own or (not own[l.key].text and l.text)):
                    own[l.key] = l
            offered = list(own.values()) + [l for l in offered if l.key not in own]
        shown = offered[:ASK_MAX_STRUCTURE_LINKS]
        if not shown:
            return None
        self.structure_asked += 1
        asked = replace(unsettled, candidates=[{
            "kind": "links", "page": info.url, "title": info.title,
            "links": [{"url": l.url, "text": l.text, "in_chrome_region": l.in_chrome_region} for l in shown]}])
        try:
            answer = await self.asker.listing_link(asked)
        except AskAborted as exc:
            self._down("structure", exc)
            return None
        record = {"page": info.url, "index": answer.index, "url": answer.url}
        if answer.url is None:
            outcome = f"no usable answer: {answer.error}" if answer.error else f"not used: {self._who()} found no link to a list"
            self._record("structure", record, outcome, answer.reason, answer.error)
            return None
        target = answer.url
        try:
            valid = on_site(target, self.award) and page_key(target) != info.key and page_key(target) not in self._visited and any(l.url == target for l in shown)
        except ValueError:
            valid = False
        if not valid:
            self._record("structure", record, "not used: the chosen link is not another page of the award site", answer.reason)
            return None
        self._record("structure", record, f"used: starting again from {target}", answer.reason)
        self.findings.append(Finding("claude", f"start from {target}",
                                     f"{'You' if self._who() != 'Claude' else 'Claude'} chose this link on {info.url} as the one that leads to the list ({answer.reason or 'no reason given'}); discovery restarts there", "medium"))
        return target

    # step 8

    async def _seeds(self, info: PageInfo, plan: _Plan, token: _Token | None) -> dict:
        if token is None:
            return {"urls": [self.url]}
        siblings = sibling_values(info, token, self.url)
        values = {token.value}
        how = ""
        if siblings:
            usable = sorted(set(siblings) | {token.value})
            while len(usable) > 1:
                low, high = usable[0], usable[-1]
                bad = [v for v in (low, high) if v != token.value and not await self._same_shape(token.render(v), plan)]
                if not bad:
                    break
                usable = [v for v in usable if v not in bad]
            values = set(usable)
            how = f"linked from the page ({', '.join(map(str, sorted(siblings)))})"
        else:
            down = token.value - 1
            for _ in range(MAX_YEAR_PROBES):
                if down < (1 if token.kind == "ordinal" else MIN_YEAR) or not await self._same_shape(token.render(down), plan):
                    break
                values.add(down)
                down -= 1
            if await self._same_shape(token.render(token.value + 1), plan):
                values.add(token.value + 1)
            how = "found by trying neighbouring values"
        if len(values) < 2:
            self.findings.append(Finding("seeds", f"one {token.kind} only ({token.value})",
                                         f"no other {token.kind} page with the same shape was found", "medium"))
            return {"urls": [self.url]}
        ordered = sorted(values, reverse=True)
        contiguous = len(ordered) == ordered[0] - ordered[-1] + 1
        var: dict = {"range": [ordered[0], ordered[-1]]} if contiguous else {"values": [ordinal(v) if token.kind == "ordinal" else str(v) for v in ordered]}
        if token.kind == "ordinal" and contiguous:
            var["format"] = "ordinal"
        label = ", ".join(ordinal(v) if token.kind == "ordinal" else str(v) for v in ordered)
        self.findings.append(Finding("seeds", f"template with a {token.kind} variable: {label}", how + ("" if contiguous else "; not consecutive, listed one by one"), "medium"))
        others = second_token(info, token, self.url)
        if others:
            self.findings.append(Finding("seeds", "another part of the URL varies too: " + ", ".join(others),
                                         "multi-variable templates are not detected; edit the seeds by hand to add it", "low"))
        return {"template": token.template, "vars": {token.var: var}}

    async def _same_shape(self, url: str, plan: _Plan) -> bool:
        info = await self._info(url)
        if info is None:
            return False
        if plan.shape and plan.shape[0] == "items" and len(plan.shape) > 1:
            return any(g.template == plan.shape[1] for g in item_groups(info, {info.key}, min_size=2))
        if plan.shape and plan.shape[0] == "authors":
            return best_outside_group(info, min_sites=2) is not None
        return True


def _describe_rule(rule: dict) -> str:
    kind = rule["type"]
    if kind == "link_text":
        return f"link text '{rule['text']}'"
    if kind == "label":
        return f"the label '{rule['label']}'"
    if kind == "css":
        return f"the CSS selector {rule['selector']}"
    if kind == "url":
        return "the only outside link that is not site chrome"
    return kind


def _describe_pagination(p: dict) -> str:
    if p["type"] == "path":
        return f"pages at {p['template']}"
    if p["type"] == "query":
        return f"pages by ?{p['param']}= (step {p['step']})"
    return "the 'next' link " + (p["rule"].get("text") or p["rule"].get("selector", ""))


def derive_name(url: str) -> str:
    """Host without www., first label (after a generic subdomain such as "store."), anything but letters and digits as '_'."""
    labels = site(url).split(".")
    label = labels[1] if len(labels) >= 3 and labels[0] in GENERIC_SUBDOMAINS else labels[0]
    return re.sub(r"[^A-Za-z0-9]+", "_", label).strip("_") or "site"


async def discover(
    url: str,
    fetchers: dict[str, Fetcher],
    *,
    name: str | None = None,
    max_samples: int = 5,
    max_fetches: int = 80,
    progress: Callable[[str], None] = print,
    ask: Asker | None = None,
) -> Discovery:
    """Work out a recipe for the award site at `url` from fetched pages.

    `fetchers` has "requests" and optionally "browser"; with only "browser" it is used for everything.
    Every fetch goes through a CachingFetcher (each URL once); more than `max_fetches` real fetches stop
    discovery with Unsettled("budget"). The returned recipe has passed `load_recipe` and a sample run.
    """
    if not re.match(r"https?://[^/\s]+", url or "", re.IGNORECASE):
        raise ValueError(f"not an http(s) URL: {url!r}")
    if not fetchers:
        raise ValueError("at least one fetcher is needed")
    return await _Discoverer(url, fetchers, name or derive_name(url), max_samples, max_fetches, progress, ask).run()


# ── The sample's pages, and corrections as labels (PR 3.4) ────────────────────

MAX_SAMPLE_PAGES = 30       # extract pages kept for the window
MAX_LABELLED_PAGES = 120    # fetch budget of a correction check
MAX_EXPLAINED = 20          # labelled pages tried one by one to name the one that doesn't fit


def _exclude_keys(recipe: dict) -> set[str]:
    rules = recipe.get("extract", {}).get("rule")
    rules = rules if isinstance(rules, list) else [rules or {}]
    return {page_key(u) for r in rules for u in r.get("exclude_urls", ())}


async def sample_pages(recipe: dict, result: RunResult, cache: "CachingFetcher", award: str,
                       limit: int = MAX_SAMPLE_PAGES) -> list[dict]:
    """The extract pages a sample visited (row sources, pages with no match, ambiguous pages), each with its
    candidate links, for the window's corrections. Reads through `cache`: the sample fetched these pages
    already, so this costs no fetch. `current` is the author link the sample took from a detail page (None when
    nothing was taken, and for a recipe whose listings hold many author links; those list their rows as links)."""
    many = recipe.get("extract", {}).get("per_page") == "many"
    order: list[str] = []
    taken: dict[str, list[str]] = {}
    for author, source in result.pairs or result.rows:
        if source not in taken:
            order.append(source)
        taken.setdefault(source, []).append(author)
    order += [u for u in result.no_match if u not in taken] + [u for u, _ in result.ambiguous if u not in taken]
    order = list(dict.fromkeys(order))[:limit]
    infos: dict[str, PageInfo] = {}
    for url in order:
        try:
            infos[url] = parse_page(await cache.fetch(url), award)
        except (FetchError, BudgetExceeded):
            continue
    chrome = sample_chrome(list(infos.values())) | _exclude_keys(recipe)
    out = []
    for url, info in infos.items():
        if many:
            links = [{"url": a, "text": "", "label": "", "context": ""} for a in taken.get(url, [])[:ASK_MAX_LINKS]]
            current = None
        else:
            shown = page_candidates(info, chrome)[:ASK_MAX_LINKS]
            current = taken[url][0] if taken.get(url) else None
            # The link the sample took is always offered (it may be chrome by the sample-wide rule, or past the cap),
            # built from the page's own link for it, so an unchanged row can always be sent back as a label.
            if current is not None and not any(l.key == page_key(current) for l in shown):
                own = next((l for l in info.links if l.key == page_key(current)), None)
                if own is not None:
                    shown = [own] + shown[:ASK_MAX_LINKS - 1]
            links = [{"url": l.url, "text": l.text, "label": l.label, "context": l.context} for l in shown]
        out.append({"page": url, "title": info.title, "current": current, "links": links})
    return out


@dataclass
class Relabel:
    """What `relabel` found. `recipe` is None when the check stopped (`reason` says why)."""
    recipe: dict | None = None
    rule: str = ""                  # in plain words
    confidence: str = ""
    evidence: str = ""
    sample: RunResult | None = None
    conflicts: list[dict] = field(default_factory=list)   # {page, problem}
    unchecked: list[str] = field(default_factory=list)    # labelled pages that could not be loaded
    warnings: list[str] = field(default_factory=list)
    reason: str = ""
    pages: list[dict] = field(default_factory=list)
    positives: int = 0              # labelled pages with the author's website
    negatives: int = 0              # labelled pages with none (or, for a listing, rejected links)

    @property
    def blocking(self) -> bool:
        return bool(self.conflicts)

    @property
    def ready(self) -> bool:
        return self.recipe is not None and not self.conflicts and bool(self.sample and self.sample.rows)


def _stopped(reason: str, **fields) -> Relabel:
    return Relabel(reason=reason, **fields)


def judge_sample(labels: dict[str, str | None], result: RunResult) -> tuple[list[dict], list[str]]:
    """(blocking conflicts, warnings) of a revised sample against the labels of the detail pages it visited.
    A positive page without a row for its labelled site, or a None page with a row, is a conflict: the
    derivation rules it out, so the page changed or the engine saw it differently. A positive link the engine's
    publisher filter dropped costs one author, never precision: a warning."""
    rows: dict[str, set[str]] = {}
    for author, source in result.pairs or result.rows:
        rows.setdefault(page_key(source), set()).add(page_key(author))
    visited = set(rows) | {page_key(u) for u in result.no_match} | {page_key(u) for u, _ in result.ambiguous}
    dropped = {(page_key(page), page_key(link)) for link, page, _ in result.publishers}
    visited |= {k for k, _ in dropped}
    visited |= {page_key(u) for u, _ in result.failed}
    conflicts, warnings = [], []
    for page, author in labels.items():
        key = page_key(page)
        if key not in visited:
            continue
        if author is None:
            if rows.get(key):
                conflicts.append({"page": page, "problem": "You chose none of the links, but the revised sample took one from this page."})
        elif page_key(author) in rows.get(key, set()):
            continue
        elif (key, page_key(author)) in dropped:
            warnings.append(f"The publisher filter leaves out the link you chose on {page}; that author won't be collected.")
        else:
            conflicts.append({"page": page, "problem": "The link you chose was not taken from this page in the revised sample."})
    return conflicts, warnings


def judge_many(labels: dict[str, dict[str, bool]], result: RunResult) -> list[dict]:
    """Blocking conflicts of a revised sample of a listing recipe: a link the user rejected that is still taken,
    and a kept link missing from a listing page the sample visited."""
    pairs = result.pairs or result.rows
    reject = {page_key(u) for marks in labels.values() for u, ok in marks.items() if not ok}
    conflicts = [{"page": source, "problem": f"A link you rejected is still taken: {author}"}
                 for author, source in pairs if page_key(author) in reject]
    taken = {(page_key(source), page_key(author)) for author, source in pairs}
    visited = {page_key(source) for _, source in pairs}
    for page, marks in labels.items():
        if page_key(page) not in visited:
            continue
        conflicts += [{"page": page, "problem": f"A link you kept was not taken: {u}"}
                      for u, ok in marks.items() if ok and (page_key(page), page_key(u)) not in taken]
    return conflicts


async def relabel(recipe: dict, labels: dict, fetchers: dict[str, Fetcher], *, sample: int,
                  progress: Callable[[str], None] = print) -> Relabel:
    """Derive the author rule again from the user's labels and check it against every one of them.

    `recipe` is the proposed recipe (a dict). `labels` maps an extract page URL to the author's URL chosen on it
    (None: none of the links), for a "one" recipe; for a "many" recipe, whose listings hold the author links,
    a page URL to {link URL: True (an author website) or False (not one)}. Only `extract.rule` is replaced; the rest
    of the recipe stays. Nothing is written anywhere, nothing is asked of Claude, and no selector or URL from the
    user is ever used: the rule is derived from the page and checked on every labelled page."""
    if not fetchers:
        raise ValueError("at least one fetcher is needed")
    if recipe.get("extract", {}).get("per_page") == "many":
        return await _relabel_many(recipe, labels, fetchers, sample, progress)
    return await _relabel_one(recipe, labels, fetchers, sample, progress)


async def _load_labelled(recipe: dict, labels: dict, fetchers, award: str):
    """(cache, [(label url, PageInfo)], unchecked, stop reason)."""
    kind = recipe.get("fetcher", "requests")
    fetcher = fetchers.get(kind) or next(iter(fetchers.values()))
    cache = CachingFetcher(fetcher, FetchBudget(MAX_LABELLED_PAGES))
    loaded, unchecked = [], []
    for url in labels:
        try:
            loaded.append((url, parse_page(await cache.fetch(url), award)))
        except FetchError:
            unchecked.append(url)
        except BudgetExceeded:
            return cache, loaded, unchecked, "Too many pages to check."
    return cache, loaded, unchecked, ""


def _revised(recipe: dict, rule: dict) -> dict:
    out = {k: v for k, v in recipe.items() if k != "discovery"}
    out["extract"] = {**recipe["extract"], "rule": rule}
    load_recipe(out)     # raises RecipeError if the derived rule is somehow invalid
    return out


async def _relabel_one(recipe, labels, fetchers, sample, progress) -> Relabel:
    award = site(recipe["site"])
    progress("Loading the pages you labelled ...")
    cache, loaded, unchecked, stop = await _load_labelled(recipe, labels, fetchers, award)
    if stop:
        return _stopped(stop, unchecked=unchecked)
    positives = [(u, i) for u, i in loaded if labels[u] is not None]
    if len(positives) < 2:
        return _stopped("Choose the author's website on at least two pages.", unchecked=unchecked)
    # The user said these links are the author's, so they are never treated as chrome.
    chosen = {page_key(labels[u]) for u, _ in positives}
    chrome = (sample_chrome([i for _, i in loaded]) | _exclude_keys(recipe)) - chosen
    chrome_urls = sorted({l.url for _, i in loaded for l in i.links if l.key in chrome and not l.internal})
    infos, cands, conflicts = [], [], []
    for url, info in loaded:
        found = page_candidates(info, chrome)
        if labels[url] is None:
            cands.append([])
        else:
            hit = next((l for l in found if l.key == page_key(labels[url])), None)
            if hit is None:
                conflicts.append({"page": url, "problem": "The link you chose is no longer on this page."})
            cands.append([hit] if hit else [])
        infos.append(info)
    if conflicts:
        return _stopped("The pages changed since they were shown.", conflicts=conflicts, unchecked=unchecked)
    multi = any(len({site(l.url) for l in page_candidates(i, chrome)}) >= 2 for i in infos)
    found = derive_extract(infos, cands, chrome_urls, award, multi=multi, labelled=True)
    if found is None:
        for k in range(min(len(infos), MAX_EXPLAINED)):
            rest_i, rest_c = infos[:k] + infos[k + 1:], cands[:k] + cands[k + 1:]
            if sum(bool(c) for c in rest_c) >= 2 and derive_extract(rest_i, rest_c, chrome_urls, award, multi=multi, labelled=True):
                conflicts.append({"page": loaded[k][0], "problem": "Your choice on this page doesn't fit your other choices."})
        reason = ("No rule fits all your choices."
                  if conflicts else "No rule picks exactly the links you chose, and no single page stands out as the odd one. Undo some of your corrections and check again, or discard.")
        return _stopped(reason, conflicts=conflicts, unchecked=unchecked)
    rule, confidence, evidence = found
    try:
        revised = _revised(recipe, rule)
    except RecipeError as exc:
        return _stopped(f"The corrected rule was not valid: {exc}", unchecked=unchecked)
    progress("Trying the corrected rule on a sample ...")
    result = await run_recipe(load_recipe(revised), cache, sample=sample, progress=lambda _l: None)
    by_page = {u: labels[u] for u, _ in loaded}
    conflicts, warnings = judge_sample(by_page, result)
    pages = await sample_pages(revised, result, cache, award)
    return Relabel(revised, _describe_rule(rule), confidence, evidence, result, conflicts, unchecked, warnings,
                   pages=pages, positives=len(positives), negatives=len(loaded) - len(positives))


async def _relabel_many(recipe, labels, fetchers, sample, progress) -> Relabel:
    award = site(recipe["site"])
    progress("Loading the pages you labelled ...")
    cache, loaded, unchecked, stop = await _load_labelled(recipe, labels, fetchers, award)
    if stop:
        return _stopped(stop, unchecked=unchecked)
    keep = {page_key(u) for url, _ in loaded for u, ok in labels[url].items() if ok}
    reject = {page_key(u) for url, _ in loaded for u, ok in labels[url].items() if not ok}
    if not reject:
        return _stopped("Mark at least one link as not an author website.", unchecked=unchecked)
    chrome = (sample_chrome([i for _, i in loaded]) | _exclude_keys(recipe) | reject) - keep
    chrome_urls = sorted({l.url for _, i in loaded for l in i.links if l.key in chrome and not l.internal})
    pages, group = [], None
    for url, info in loaded:
        og = best_outside_group(info, chrome, MIN_SAMPLE_AUTHOR_SITES)
        if og:
            group = group or og
            pages.append((info, {l.key for l in og.links}))
    if group is None:
        return _stopped("No group of author links stands out on these pages once your choices are applied.", unchecked=unchecked)
    found = derive_many(pages, group, chrome_urls, award, keep=keep, reject=reject)
    if found is None:
        return _stopped("No rule can drop the links you marked and keep the others.", unchecked=unchecked)
    rule, what = found
    try:
        revised = _revised(recipe, rule)
    except RecipeError as exc:
        return _stopped(f"The corrected rule was not valid: {exc}", unchecked=unchecked)
    progress("Trying the corrected rule on a sample ...")
    result = await run_recipe(load_recipe(revised), cache, sample=sample, progress=lambda _l: None)
    conflicts = judge_many({url: labels[url] for url, _ in loaded}, result)
    out_pages = await sample_pages(revised, result, cache, award)
    return Relabel(revised, _describe_rule(rule), "medium", what, result, conflicts, unchecked, [], pages=out_pages,
                   positives=len(keep), negatives=len(reject))
