import asyncio
import csv
import tempfile
import unittest
from pathlib import Path

from author_crawler.config import RECIPES_DIR
from author_crawler.scrapers import engine
from author_crawler.scrapers.engine import (
    EngineError, expand_seeds, pagination_url, read_input_urls, run_recipe, write_rows,
)
from author_crawler.scrapers.fetch import FetchError
from author_crawler.scrapers.recipe import Pagination, load_recipe
from tests.fakes import FakeFetcher


def a(href, text="", img=False):
    inner = '<img src="x.png">' if img else text
    return f'<a href="{href}">{inner}</a>'


def html(*parts):
    return "<html><body>" + "".join(parts) + "</body></html>"


def recipe(**overrides):
    data = {
        "name": "demo", "site": "https://award.test", "concurrency": 1,
        "seeds": {"urls": ["https://award.test/start"]},
        "extract": {"per_page": "one", "rule": {"type": "link_text", "text": "website"}},
    }
    data.update(overrides)
    return load_recipe(data)


def run(rec, pages=None, errors=None, **kwargs):
    """Run `rec` on a FakeFetcher; returns (result, fetcher, progress lines)."""
    fetcher = FakeFetcher(pages, errors)
    lines: list[str] = []
    result = asyncio.run(run_recipe(rec, fetcher, progress=lines.append, **kwargs))
    return result, fetcher, lines


class TestBookfestLike(unittest.TestCase):
    """year x season template, path pagination to a 404, image cards, 'Author's Website' link."""

    REC = dict(
        seeds={"template": "https://award.test/books-{season}-{year}/",
               "vars": {"season": {"values": ["spring", "fall"]}, "year": {"range": [2021, 2020]}}},
        layers=[{"pagination": {"type": "path", "template": "{url}page/{n}/"},
                 "follow": {"type": "wraps_img", "exclude_regex": "^https://award\\.test/(?:$|books-)"}}],
        extract={"per_page": "one", "rule": {"type": "link_text", "text": "author's website"}},
    )
    PAGES = {
        "https://award.test/books-spring-2021/": html(
            a("https://award.test/book/one/", img=True), a("https://award.test/book/two/", img=True),
            a("https://award.test/", img=True), a("/about", "About")),
        "https://award.test/books-spring-2021/page/2/": html(a("https://award.test/book/three/", img=True)),
        "https://award.test/books-fall-2020/": html(a("https://award.test/book/four/", img=True)),
        "https://award.test/book/one/": html(a("https://jane-doe-books.test/", "Author's Website")),
        "https://award.test/book/two/": html(a("#", "Author\u2019s Website")),
        "https://award.test/book/three/": html(a("https://award.test/author/x", "Author's Website")),
        "https://award.test/book/four/": html(a("https://jane-doe-books.test/#top", "Author's Website"),
                                              a("https://sam-roe.test/", "Author's Website")),
    }

    def test_full_run(self):
        result, fetcher, lines = run(recipe(**self.REC), self.PAGES)
        self.assertEqual(result.rows, [("https://jane-doe-books.test/", "https://award.test/book/one/")])
        # book two has an unusable link, three only an award-site one: no match
        self.assertEqual(sorted(result.no_match),
                         ["https://award.test/book/three/", "https://award.test/book/two/"])
        # book four names two different sites: skipped, not guessed
        self.assertEqual(result.ambiguous, [("https://award.test/book/four/", ["jane-doe-books.test", "sam-roe.test"])])

    def test_pagination_stops_at_the_missing_page(self):
        _, fetcher, _ = run(recipe(**self.REC), self.PAGES)
        self.assertIn("https://award.test/books-spring-2021/page/3/", fetcher.fetched)
        self.assertNotIn("https://award.test/books-spring-2021/page/4/", fetcher.fetched)
        self.assertEqual(fetcher.fetched.count("https://award.test/books-spring-2021/page/2/"), 1)

    def test_first_page_failures_are_reported_but_later_404s_are_not(self):
        result, _, _ = run(recipe(**self.REC), self.PAGES)
        failed = [url for url, _ in result.failed]
        self.assertEqual(sorted(failed), ["https://award.test/books-fall-2021/", "https://award.test/books-spring-2020/"])

    def test_non_404_error_in_the_middle_of_pagination_is_reported(self):
        errors = {"https://award.test/books-spring-2021/page/2/": FetchError("HTTP 500", status=500)}
        result, _, _ = run(recipe(**self.REC), self.PAGES, errors)
        self.assertIn(("https://award.test/books-spring-2021/page/2/", "HTTP 500"), result.failed)

    def test_progress_lines_and_layer_counts(self):
        result, _, lines = run(recipe(**self.REC), self.PAGES)
        self.assertEqual(result.layer_counts, [(4, 4)])
        self.assertEqual(lines[0], "Layer 1: 4 pages -> 4 links")
        self.assertTrue(lines[1].startswith("Extract: 4 pages"))

    def test_year_range_override_changes_the_seeds(self):
        _, fetcher, _ = run(recipe(**self.REC), self.PAGES, year_range=(2019, 2019))
        listing = [u for u in fetcher.fetched if "books-" in u]
        self.assertEqual(sorted(listing), ["https://award.test/books-fall-2019/", "https://award.test/books-spring-2019/"])

    def test_year_range_needs_a_year_variable(self):
        with self.assertRaisesRegex(EngineError, "'year' variable"):
            run(recipe(), {}, year_range=(2020, 2021))


class TestMcaLike(unittest.TestCase):
    """Offset pagination on a site that repeats its last page forever; label extract."""

    REC = dict(
        seeds={"urls": ["https://award.test/category/6"]},
        layers=[{"pagination": {"type": "query", "param": "offset", "start": 0, "step": 100, "extra": {"limit": "100"}},
                 "follow": {"type": "url", "scope": ".wrap", "url_regex": "/product/\\d+$"}}],
        extract={"per_page": "one", "rule": {"type": "label", "label": "Website", "scope": ".sku"}},
    )

    def pages(self):
        first = html('<div class="wrap">' + a("/product/1") + a("/product/2") + "</div>", a("/product/99"))
        last = html('<div class="wrap">' + a("/product/3") + "</div>")
        product = lambda n: html(f'<div class="sku"><strong>Website:</strong> {a(f"https://author-{n}.test/", "site")}</div>',
                                 a("https://shop.test/", "Website"))
        return {
            "https://award.test/category/6?offset=0&limit=100": first,
            "https://award.test/category/6?offset=100&limit=100": last,
            "https://award.test/category/6?offset=200&limit=100": last,   # the repeat
            "https://award.test/category/6?offset=300&limit=100": last,
            **{f"https://award.test/product/{n}": product(n) for n in (1, 2, 3)},
        }

    def test_stops_when_the_last_page_repeats(self):
        result, fetcher, _ = run(recipe(**self.REC), self.pages())
        listing = [u for u in fetcher.fetched if "category" in u]
        self.assertEqual(len(listing), 3)  # 0, 100, and the repeat at 200 which yields nothing new
        self.assertNotIn("https://award.test/category/6?offset=300&limit=100", fetcher.fetched)
        self.assertEqual([r[0] for r in result.rows],
                         ["https://author-1.test/", "https://author-2.test/", "https://author-3.test/"])

    def test_scope_kept_products_outside_the_wrap_out(self):
        _, fetcher, _ = run(recipe(**self.REC), self.pages())
        self.assertNotIn("https://award.test/product/99", fetcher.fetched)

    def test_max_pages_caps_a_listing(self):
        rec = self.REC | {"layers": [self.REC["layers"][0] | {"max_pages": 1}]}
        _, fetcher, _ = run(recipe(**rec), self.pages())
        self.assertEqual([u for u in fetcher.fetched if "category" in u], ["https://award.test/category/6?offset=0&limit=100"])


class TestPageturnerLike(unittest.TestCase):
    """Three levels of pages: year -> category -> winner -> first external link."""

    REC = dict(
        seeds={"urls": ["https://award.test/2024-award-winners"]},
        layers=[
            {"follow": {"type": "url", "url_regex": "/2024-[a-z-]*award", "exclude_regex": "winners$"}},
            {"follow": [{"type": "link_text", "text": "see more"}, {"type": "url", "url_regex": "/users/"}]},
        ],
        extract={"per_page": "one", "rule": {"type": "first_external"}},
    )
    PAGES = {
        "https://award.test/2024-award-winners": html(
            a("/2024-fiction-award", "Fiction"), a("/2024-poetry-award", "Poetry"),
            a("/2024-award-winners", "Winners"), a("https://elsewhere.test/2024-x-award", "off-site")),
        "https://award.test/2024-fiction-award": html(a("/fiction-award-2024/jane", "See more"), a("/users/sam", "Sam")),
        "https://award.test/2024-poetry-award": html(a("/fiction-award-2024/jane", "See more")),   # repeated link
        "https://award.test/fiction-award-2024/jane": html(
            a("https://www.amazon.com/dp/1", "Buy"), a("https://jane-doe-books.test/", "Home")),
        "https://award.test/users/sam": html(a("https://award.test/x"), a("https://sam-roe.test/", "Home")),
    }

    def test_three_levels(self):
        result, fetcher, lines = run(recipe(**self.REC), self.PAGES)
        self.assertEqual(result.rows, [
            ("https://jane-doe-books.test/", "https://award.test/fiction-award-2024/jane"),
            ("https://sam-roe.test/", "https://award.test/users/sam"),
        ])
        self.assertEqual(result.layer_counts, [(1, 2), (2, 2)])
        self.assertEqual(lines[:2], ["Layer 1: 1 pages -> 2 links", "Layer 2: 2 pages -> 2 links"])
        self.assertNotIn("https://elsewhere.test/2024-x-award", fetcher.fetched)
        self.assertEqual(fetcher.fetched.count("https://award.test/fiction-award-2024/jane"), 1)


class TestIndieExcellenceLike(unittest.TestCase):
    REC = dict(
        seeds={"template": "https://award.test/{annual}-annual-finalists",
               "vars": {"annual": {"range": [19, 18], "format": "ordinal"}}},
        extract={"per_page": "many", "rule": {"type": "wraps_img", "exclude_regex": "wixstatic"}},
    )
    PAGES = {
        "https://award.test/19th-annual-finalists": html(
            a("https://jane-doe-books.test/", img=True), a("https://sam-roe.test/x", img=True),
            a("https://static.wixstatic.com/img", img=True), a("https://www.facebook.com/p", img=True),
            a("https://award.test/home", img=True), a("https://plain.test/", "no image")),
        "https://award.test/18th-annual-finalists": html(
            a("https://sam-roe.test/x/", img=True), a("https://ann-lee.test/", img=True)),
    }

    def test_many_per_page_with_dedupe_across_pages(self):
        result, fetcher, _ = run(recipe(**self.REC), self.PAGES)
        self.assertEqual(fetcher.fetched,
                         ["https://award.test/19th-annual-finalists", "https://award.test/18th-annual-finalists"])
        self.assertEqual(result.rows, [
            ("https://jane-doe-books.test/", "https://award.test/19th-annual-finalists"),
            ("https://sam-roe.test/x", "https://award.test/19th-annual-finalists"),   # first source wins
            ("https://ann-lee.test/", "https://award.test/18th-annual-finalists"),
        ])
        self.assertEqual(result.layer_counts, [])

    def test_many_never_reports_ambiguity(self):
        result, _, _ = run(recipe(**self.REC), self.PAGES)
        self.assertEqual(result.ambiguous, [])


class TestExtractPagination(unittest.TestCase):
    REC = dict(
        seeds={"urls": ["https://award.test/authors"]},
        extract={"per_page": "many", "rule": {"type": "wraps_img"},
                 "pagination": {"type": "path", "template": "{url}page/{n}/"}},
    )

    def pages(self, repeat_last=False):
        pages = {
            "https://award.test/authors": html(a("https://author-1.test/", img=True), a("https://author-2.test/", img=True)),
            "https://award.test/authors/page/2/": html(a("https://author-3.test/", img=True), a("https://author-2.test/", img=True)),
            "https://award.test/authors/page/3/": html(a("https://author-4.test/", img=True)),
        }
        if repeat_last:
            for n in (4, 5, 6):
                pages[f"https://award.test/authors/page/{n}/"] = pages["https://award.test/authors/page/3/"]
        return pages

    def test_rows_from_every_page_with_their_own_source(self):
        result, fetcher, _ = run(recipe(**self.REC), self.pages())
        self.assertEqual(result.rows, [
            ("https://author-1.test/", "https://award.test/authors"),
            ("https://author-2.test/", "https://award.test/authors"),
            ("https://author-3.test/", "https://award.test/authors/page/2/"),
            ("https://author-4.test/", "https://award.test/authors/page/3/"),
        ])
        self.assertEqual(fetcher.fetched[-1], "https://award.test/authors/page/4/")  # the 404 that ends it
        self.assertEqual(result.failed, [])
        self.assertEqual(result.no_match, [])

    def test_site_repeating_its_last_page_stops(self):
        result, fetcher, _ = run(recipe(**self.REC), self.pages(repeat_last=True))
        self.assertEqual(len(result.rows), 4)
        self.assertEqual(fetcher.fetched[-1], "https://award.test/authors/page/4/")  # repeat: nothing new, so no page 5

    def test_max_pages(self):
        rec = self.REC | {"extract": self.REC["extract"] | {"max_pages": 2}}
        result, fetcher, _ = run(recipe(**rec), self.pages())
        self.assertEqual(len(fetcher.fetched), 2)
        self.assertEqual(len(result.rows), 3)

    def test_sample_reads_two_pages(self):
        result, fetcher, _ = run(recipe(**self.REC), self.pages(), sample=5)
        self.assertEqual(fetcher.fetched, ["https://award.test/authors", "https://award.test/authors/page/2/"])
        self.assertEqual(len(result.rows), 3)

    def test_first_page_failure_is_reported_once(self):
        result, _, _ = run(recipe(**self.REC), {})
        self.assertEqual(result.failed, [("https://award.test/authors", "HTTP 404")])
        self.assertEqual(result.no_match, [])

    def test_empty_first_page_is_no_match(self):
        result, _, _ = run(recipe(**self.REC), {"https://award.test/authors": html()})
        self.assertEqual(result.no_match, ["https://award.test/authors"])

    def test_works_after_layers_and_next_pagination(self):
        rec = recipe(
            layers=[{"follow": {"type": "url", "url_regex": "/list"}}],
            extract={"per_page": "many", "rule": {"type": "wraps_img"},
                     "pagination": {"type": "next", "rule": {"type": "link_text", "text": "next"}}},
        )
        pages = {
            "https://award.test/start": html(a("/list")),
            "https://award.test/list": html(a("https://author-1.test/", img=True), a("/list2", "Next")),
            "https://award.test/list2": html(a("https://author-2.test/", img=True)),
        }
        result, _, _ = run(rec, pages)
        self.assertEqual([r[0] for r in result.rows], ["https://author-1.test/", "https://author-2.test/"])


class TestInputDrivenNaiweLike(unittest.TestCase):
    REC = dict(seeds={"input": True}, site="https://news.award.test",
               extract={"per_page": "one", "rule": {"type": "label", "label": "Author", "exclude_regex": "award\\.test"}})

    def test_input_urls_and_label(self):
        pages = {
            "https://news.award.test/review-1": html('<p>Author: ' + a("https://jane-doe-books.test/", "Jane") + "</p>"),
            "https://news.award.test/review-2": html('<p>Author: ' + a("https://www.amazon.com/jane", "Jane") + "</p>"),
            "https://news.award.test/review-3": html("<p>No author line</p>"),
            "https://news.award.test/review-4": html('<p>Author: ' + a("https://www.award.test/jane", "Jane") + "</p>"),
        }
        urls = [f"https://news.award.test/review-{n}" for n in (1, 2, 3, 4, 5)]
        result, _, _ = run(recipe(**self.REC), pages, input_urls=urls)
        self.assertEqual(result.rows, [("https://jane-doe-books.test/", "https://news.award.test/review-1")])
        self.assertEqual(len(result.no_match), 3)
        self.assertEqual([u for u, _ in result.failed], ["https://news.award.test/review-5"])

    def test_missing_input_is_an_error(self):
        with self.assertRaisesRegex(EngineError, "--input"):
            run(recipe(**self.REC), {})
        with self.assertRaisesRegex(EngineError, "--input"):
            run(recipe(**self.REC), {}, input_urls=[])


class TestExtractRules(unittest.TestCase):
    REC = dict(extract={"per_page": "one", "rule": {"type": "url", "url_regex": "\\.test/$"}})

    def test_two_different_sites_on_a_one_author_page_is_ambiguous(self):
        pages = {"https://award.test/start": html(a("https://jane-doe-books.test/"), a("https://sam-roe.test/"))}
        result, _, _ = run(recipe(**self.REC), pages)
        self.assertEqual(result.rows, [])
        self.assertEqual(result.ambiguous, [("https://award.test/start", ["jane-doe-books.test", "sam-roe.test"])])
        self.assertIn("ambiguous", "\n".join(engine.summary_lines(result)))

    def test_several_links_on_one_site_take_the_first(self):
        pages = {"https://award.test/start": html(a("https://www.jane-doe-books.test/"), a("https://jane-doe-books.test/"))}
        result, _, _ = run(recipe(**self.REC), pages)
        self.assertEqual(result.rows, [("https://www.jane-doe-books.test/", "https://award.test/start")])

    def test_blocked_and_award_site_links_are_dropped(self):
        pages = {"https://award.test/start": html(
            a("https://www.goodreads.com/x/"), a("https://www.award.test/"), a("https://shop.award.test/"),
            a("https://jane-doe-books.test/"))}
        result, _, _ = run(recipe(**self.REC), pages)
        self.assertEqual(result.rows, [("https://jane-doe-books.test/", "https://award.test/start")])

    def test_link_to_the_page_itself_is_dropped(self):
        pages = {"https://award.test/start": ("https://self.test/page", html(a("https://self.test/page/")))}
        result, _, _ = run(recipe(**self.REC), pages)
        self.assertEqual(result.rows, [])
        self.assertEqual(result.no_match, ["https://award.test/start"])

    def test_links_resolve_against_the_final_url(self):
        pages = {"https://award.test/start": ("https://award.test/moved/", html(a("/rel", "website")))}
        rec = recipe(extract={"per_page": "one", "rule": {"type": "link_text", "text": "website"}})
        result, _, _ = run(rec, pages)
        self.assertEqual(result.no_match, ["https://award.test/start"])  # /rel is on the award site

    def test_same_author_on_two_pages_first_source_wins(self):
        pages = {
            "https://award.test/start": html(a("https://award.test/p1", "one"), a("https://award.test/p2", "two")),
            "https://award.test/p1": html(a("https://jane-doe-books.test/", "website")),
            "https://award.test/p2": html(a("http://www.jane-doe-books.test", "website")),
        }
        rec = recipe(layers=[{"follow": {"type": "url", "url_regex": "/p\\d"}}])
        result, _, _ = run(rec, pages)
        self.assertEqual(result.rows, [("https://jane-doe-books.test/", "https://award.test/p1")])

    def test_failed_fetch_is_reported_and_the_run_continues(self):
        pages = {
            "https://award.test/start": html(a("https://award.test/p1"), a("https://award.test/p2"), a("https://award.test/p3")),
            "https://award.test/p1": html(a("https://jane-doe-books.test/", "website")),
            "https://award.test/p3": html(a("https://sam-roe.test/", "website")),
        }
        rec = recipe(layers=[{"follow": {"type": "url", "url_regex": "/p\\d"}}],
                     extract={"per_page": "one", "rule": {"type": "link_text", "text": "website"}})
        errors = {"https://award.test/p2": FetchError("timed out")}
        result, _, _ = run(rec, pages, errors)
        self.assertEqual(len(result.rows), 2)
        self.assertEqual(result.failed, [("https://award.test/p2", "timed out")])


class TestNextPagination(unittest.TestCase):
    REC = dict(layers=[{"pagination": {"type": "next", "rule": {"type": "link_text", "text": "next"}},
                        "follow": {"type": "url", "url_regex": "/b/"}}],
               extract={"per_page": "one", "rule": {"type": "link_text", "text": "website"}})

    def test_follows_next_links_and_survives_a_cycle(self):
        pages = {
            "https://award.test/start": html(a("/b/1"), a("/l2", "Next \u2192")),
            "https://award.test/l2": html(a("/b/2"), a("/start", "Next")),     # back to the start
            "https://award.test/b/1": html(a("https://jane-doe-books.test/", "website")),
            "https://award.test/b/2": html(a("https://sam-roe.test/", "website")),
        }
        result, _, _ = run(recipe(**self.REC), pages)
        self.assertEqual([r[0] for r in result.rows], ["https://jane-doe-books.test/", "https://sam-roe.test/"])

    def test_stops_when_there_is_no_next_link(self):
        pages = {"https://award.test/start": html(a("/b/1")), "https://award.test/b/1": html()}
        result, fetcher, _ = run(recipe(**self.REC), pages)
        self.assertEqual(fetcher.fetched, ["https://award.test/start", "https://award.test/b/1"])


class TestSampleMode(unittest.TestCase):
    def test_sample_limits_every_step(self):
        listing = lambda *ns: html(*(a(f"/b/{n}") for n in ns))
        pages = {
            "https://award.test/s1/": listing(1, 2, 3),
            "https://award.test/s1/page/2/": listing(4, 5),
            "https://award.test/s1/page/3/": listing(6),
            "https://award.test/s2/": listing(7),
            **{f"https://award.test/b/{n}": html(a(f"https://author-{n}.test/", "website")) for n in range(1, 8)},
        }
        rec = recipe(seeds={"urls": ["https://award.test/s1/", "https://award.test/s2/"]},
                     layers=[{"pagination": {"type": "path", "template": "{url}page/{n}/"},
                              "follow": {"type": "url", "url_regex": "/b/"}}],
                     extract={"per_page": "one", "rule": {"type": "link_text", "text": "website"}})
        result, fetcher, _ = run(rec, pages, sample=2)
        listing_fetches = [u for u in fetcher.fetched if "/b/" not in u]
        self.assertEqual(listing_fetches, ["https://award.test/s1/", "https://award.test/s1/page/2/"])
        self.assertEqual([u for u in fetcher.fetched if "/b/" in u], ["https://award.test/b/1", "https://award.test/b/2"])
        self.assertEqual(len(result.rows), 2)

    def test_sample_without_layers_limits_extract_pages(self):
        rec = recipe(seeds={"urls": [f"https://award.test/p{n}" for n in range(5)]})
        _, fetcher, _ = run(rec, {})
        self.assertEqual(len(fetcher.fetched), 5)
        _, fetcher, _ = run(rec, {}, sample=3)
        self.assertEqual(fetcher.fetched, ["https://award.test/p0"])  # first seed only


class TestShippedRecipes(unittest.TestCase):
    """The hand-written recipes on made-up pages shaped like the sites they were derived from."""

    def test_a_share_button_is_never_an_authors_website(self):
        site = "https://awards.example.com"
        for rule in ({"type": "first_external"}, {"type": "link_text", "text": "website"}):
            rec = load_recipe({"name": "demo", "site": site, "seeds": {"urls": [f"{site}/winners"]},
                               "layers": [{"follow": {"type": "url", "url_regex": "/book/"}}], "extract": {"per_page": "one", "rule": rule}})
            share = "".join(a(u, "Website") for u in ("https://www.addtoany.com/share", "https://www.addthis.com/bookmark.php", "https://sharethis.com/x", "https://www.shareaholic.com/share"))
            pages = {f"{site}/winners": html(a("/book/1"), a("/book/2")), f"{site}/book/1": html(share),
                     f"{site}/book/2": html(share, a("https://jane-doe-books.test/", "Website"))}
            with self.subTest(rule["type"]):
                result = asyncio.run(run_recipe(rec, FakeFetcher(pages), progress=lambda _: None))
                self.assertEqual([r[0] for r in result.rows], ["https://jane-doe-books.test/"])
                self.assertEqual(result.no_match, [f"{site}/book/1"])

    def test_bookfest_skips_site_pages_and_reads_the_author_link(self):
        rec = load_recipe(RECIPES_DIR / "bookfest.json")
        site = "https://www.thebookfest.com"
        pages = {
            f"{site}/pavillion/books-spring-2026/": html(
                a(f"{site}/book/x/", img=True), a(f"{site}/", img=True), a("/pavillion/books-fall-2026/", img=True),
                a("/award-winners-2026", img=True), a("/old-slug/", img=True)),
            f"{site}/book/x/": html(a("https://jane-doe-books.test/", "Author\u2019s Website")),
            f"{site}/old-slug/": html(a("https://sam-roe.test/", "Author's Website")),
        }
        result = asyncio.run(run_recipe(rec, FakeFetcher(pages), year_range=(2026, 2026), progress=lambda _: None))
        self.assertEqual([r[0] for r in result.rows], ["https://jane-doe-books.test/", "https://sam-roe.test/"])

    def test_mca_store_stops_on_repeated_page(self):
        rec = load_recipe(RECIPES_DIR / "mca_store.json")
        base = "https://store.momschoiceawards.com"
        card = lambda n: f'<div class="product-wrap">{a(f"{base}/product/{n}")}</div>'
        last = html(card(2))
        pages = {
            f"{base}/category/6?offset=0&limit=100": html(card(1)),
            f"{base}/category/6?offset=100&limit=100": last,
            f"{base}/category/6?offset=200&limit=100": last,
            f"{base}/product/1": html(f'<div class="pro-details-sku"><strong>Website:</strong> {a("https://jane-doe-books.test/")}</div>'),
            f"{base}/product/2": html(f'<div class="pro-details-sku"><strong>Website:</strong> {a("https://sam-roe.test/")}</div>'),
        }
        fetcher = FakeFetcher(pages)
        result = asyncio.run(run_recipe(rec, fetcher, progress=lambda _: None))
        self.assertEqual(len(result.rows), 2)
        self.assertNotIn(f"{base}/category/6?offset=300&limit=100", fetcher.fetched)

    def test_indie_excellence_ordinal_seeds(self):
        rec = load_recipe(RECIPES_DIR / "indie_excellence.json")
        urls = expand_seeds(rec.seeds)
        self.assertEqual(urls[0], "https://www.indieexcellence.com/19th-annual-finalists")
        self.assertEqual(urls[-1], "https://www.indieexcellence.com/13th-annual-finalists")
        self.assertEqual(len(urls), 7)


class TestSeeds(unittest.TestCase):
    def test_public_ordinal_helper(self):
        self.assertEqual([engine.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 112)],
                         ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "112th"])

    def test_ordinals(self):
        rec = recipe(seeds={"template": "https://award.test/{n}", "vars": {"n": {"range": [1, 24], "format": "ordinal"}}})
        urls = expand_seeds(rec.seeds)
        names = [u.rsplit("/", 1)[1] for u in urls]
        self.assertEqual(names[:4], ["1st", "2nd", "3rd", "4th"])
        self.assertEqual(names[10:13], ["11th", "12th", "13th"])
        self.assertEqual(names[20:24], ["21st", "22nd", "23rd", "24th"])
        self.assertEqual(len(urls), 24)

    def test_range_counts_up_or_down_inclusive(self):
        up = recipe(seeds={"template": "https://award.test/{y}", "vars": {"y": {"range": [2019, 2021]}}})
        down = recipe(seeds={"template": "https://award.test/{y}", "vars": {"y": {"range": [2021, 2019]}}})
        self.assertEqual([u[-4:] for u in expand_seeds(up.seeds)], ["2019", "2020", "2021"])
        self.assertEqual([u[-4:] for u in expand_seeds(down.seeds)], ["2021", "2020", "2019"])

    def test_cartesian_product_first_variable_is_outermost(self):
        rec = recipe(seeds={"template": "https://award.test/{season}/{year}",
                            "vars": {"year": {"range": [1, 2]}, "season": {"values": ["a", "b"]}}})
        self.assertEqual([u.removeprefix("https://award.test/") for u in expand_seeds(rec.seeds)], ["a/1", "a/2", "b/1", "b/2"])

    def test_year_override_keeps_ordinal_format_and_other_vars(self):
        rec = recipe(seeds={"template": "https://award.test/{year}-{s}", "vars": {"year": {"range": [1, 2]}, "s": {"values": ["x"]}}})
        self.assertEqual([u.removeprefix("https://award.test/") for u in expand_seeds(rec.seeds, year_range=(5, 4))], ["5-x", "4-x"])

    def test_duplicate_seeds_collapse(self):
        rec = recipe(seeds={"urls": ["https://award.test/a", "https://www.award.test/a/"]})
        self.assertEqual(expand_seeds(rec.seeds), ["https://award.test/a"])


class TestPaginationUrl(unittest.TestCase):
    PATH = Pagination(type="path", template="{url}page/{n}/")

    def test_path_adds_exactly_one_trailing_slash(self):
        self.assertEqual(pagination_url(self.PATH, "https://award.test/books/", 0), "https://award.test/books/")
        self.assertEqual(pagination_url(self.PATH, "https://award.test/books/", 1), "https://award.test/books/page/2/")
        self.assertEqual(pagination_url(self.PATH, "https://award.test/books", 1), "https://award.test/books/page/2/")
        self.assertEqual(pagination_url(self.PATH, "https://award.test/books//", 2), "https://award.test/books/page/3/")

    def test_path_slash_goes_before_the_query(self):
        self.assertEqual(pagination_url(self.PATH, "https://award.test/books?x=1", 1), "https://award.test/books/page/2/?x=1")

    def test_query_sets_param_and_extras(self):
        p = Pagination(type="query", param="offset", start=0, step=100, extra=(("limit", "100"),))
        self.assertEqual(pagination_url(p, "https://award.test/c", 0), "https://award.test/c?offset=0&limit=100")
        self.assertEqual(pagination_url(p, "https://award.test/c", 3), "https://award.test/c?offset=300&limit=100")

    def test_query_keeps_other_params_and_replaces_same_named(self):
        p = Pagination(type="query", param="offset", start=0, step=50, extra=(("limit", "50"),))
        got = pagination_url(p, "https://award.test/c?cat=7&offset=999&limit=10&sort=a", 2)
        self.assertEqual(got, "https://award.test/c?cat=7&offset=100&limit=50&sort=a")

    def test_query_first_bare(self):
        p = Pagination(type="query", param="page", start=1, step=1, first_bare=True)
        self.assertEqual(pagination_url(p, "https://award.test/c?cat=7", 0), "https://award.test/c?cat=7")
        self.assertEqual(pagination_url(p, "https://award.test/c?cat=7", 1), "https://award.test/c?cat=7&page=2")

    def test_query_without_first_bare_starts_at_start(self):
        p = Pagination(type="query", param="page", start=1, step=1)
        self.assertEqual(pagination_url(p, "https://award.test/c", 0), "https://award.test/c?page=1")

    def test_query_drops_fragment(self):
        p = Pagination(type="query", param="page")
        self.assertEqual(pagination_url(p, "https://award.test/c#x", 1), "https://award.test/c?page=2")


class TestFiles(unittest.TestCase):
    def test_write_rows_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deep" / "out.csv"
            write_rows([("https://jane-doe-books.test/", "https://award.test/p, 1"), ("https://sam-roe.test/", "https://award.test/p2")], path)
            raw = path.read_bytes()
            self.assertNotIn(b"\r\r", raw)
            with open(path, newline="", encoding="utf-8") as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows[0], ["author_website_url", "source_url"])
        self.assertEqual(rows[1], ["https://jane-doe-books.test/", "https://award.test/p, 1"])
        self.assertEqual(len(rows), 3)

    def test_read_input_urls_takes_the_first_url_cell_of_each_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "in.csv"
            path.write_text(
                "Category,URL\nFiction,https://award.test/fiction\n\n"
                "https://award.test/poetry,Poetry\n\"not a url\",\"see https://x.test\"\n"
                "Fiction again,https://award.test/fiction/\n", encoding="utf-8")
            self.assertEqual(read_input_urls(path), ["https://award.test/fiction", "https://award.test/poetry"])

    def test_read_input_urls_handles_bom_and_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "in.csv"
            path.write_text("\ufeffurl\nhttps://award.test/a\n", encoding="utf-8")
            self.assertEqual(read_input_urls(path), ["https://award.test/a"])

    def test_summary_lines_truncate_long_reports(self):
        result = engine.RunResult(failed=[(f"https://award.test/{n}", "HTTP 500") for n in range(15)])
        lines = engine.summary_lines(result)
        self.assertEqual(len(lines), 12)
        self.assertIn("5 more", lines[-1])


class TestSkipPublishers(unittest.TestCase):
    REC = dict(
        layers=[{"follow": {"type": "url", "url_regex": "/product/"}}],
        extract={"per_page": "one", "rule": {"type": "link_text", "text": "website"},
                 "skip_publishers": {"authors": "a[href*='author/search']"}},
    )

    @staticmethod
    def product(author, link):
        names = a("/author/search?author=x", author) if author else ""
        return html(names, a(link, "Website"))

    def pages(self, *books):
        pages = {"https://award.test/start": html(*(a(f"/product/{i}", "Book") for i in range(len(books))))}
        for i, (author, link) in enumerate(books):
            pages[f"https://award.test/product/{i}"] = self.product(author, link)
        return pages

    def test_publisher_links_are_dropped_and_reported(self):
        pages = self.pages(
            ("Jane Doe", "https://janedoe.test/"),
            ("Sam Roe", "https://bigpublisher.test/sam"),
            ("Ann Poe", "https://bigpublisher.test/ann"),
            ("Max Low", "https://indie.test/shop/my-book"),
            ("Kim Fox", "https://kimfox.test/"),
        )
        with self.assertLogs("author_crawler.scrapers.engine", level="INFO") as logs:
            result, fetcher, lines = run(recipe(**self.REC), pages)
        self.assertEqual([url for url, _ in result.rows], ["https://janedoe.test/", "https://kimfox.test/"])
        self.assertEqual(
            [(url, reason) for url, _, reason in result.publishers],
            [("https://bigpublisher.test/sam", "same site serves several authors"),
             ("https://bigpublisher.test/ann", "same site serves several authors"),
             ("https://indie.test/shop/my-book", "shop or catalog page")])
        self.assertEqual(result.publishers[0][1], "https://award.test/product/1")
        self.assertEqual(result.no_match, [])
        self.assertEqual(len(fetcher.fetched), 6)
        self.assertIn("Extract: 5 pages -> 2 author URLs", lines)
        self.assertEqual(len(logs.output), 3)
        summary = engine.summary_lines(result, limit=2)
        self.assertIn(", 3 publisher links dropped", summary[0])
        self.assertEqual(sum(line.startswith("  dropped (") for line in summary), 2)
        self.assertIn("1 more", summary[-1])

    def test_counted_before_deduplication(self):
        pages = self.pages(("Sam Roe", "https://bigpublisher.test/"), ("Ann Poe", "https://bigpublisher.test/"))
        result, _, _ = run(recipe(**self.REC), pages)
        self.assertEqual(result.rows, [])
        self.assertEqual(len(result.publishers), 2)

    def test_recipe_without_the_check_keeps_them_and_says_nothing(self):
        rec = dict(self.REC, extract={"per_page": "one", "rule": {"type": "link_text", "text": "website"}})
        pages = self.pages(("Sam Roe", "https://indie.test/shop/a"), ("Ann Poe", "https://indie.test/shop/b"))
        result, _, _ = run(recipe(**rec), pages)
        self.assertEqual(len(result.rows), 2)
        self.assertEqual(result.publishers, [])
        self.assertNotIn("publisher", engine.summary_lines(result)[0])

    def test_shipped_mca_recipe_has_the_check(self):
        rec = load_recipe(RECIPES_DIR / "mca_store.json")
        self.assertEqual(rec.extract.skip_publishers_authors, "a[href*='author/search']")


if __name__ == "__main__":
    unittest.main()
