import asyncio
import re
import unittest

from author_crawler.scrapers import discover as dsc
from author_crawler.scrapers.discover import (
    AUTHOR_LINK_WORDS, CachingFetcher, FetchBudget, Group, derive_extract, find_token, item_groups,
    pagination_candidates, parse_page, second_token, sibling_values, spread, url_template,
)
from author_crawler.scrapers.engine import RunResult, run_recipe
from author_crawler.scrapers.fetch import FetchError, Page
from author_crawler.scrapers.recipe import load_recipe
from tests import sites
from tests.fakes import FakeFetcher

HOST = sites.HOST


def discover(site, fetchers=None, **kwargs):
    fetchers = fetchers or {"requests": FakeFetcher(site.pages)}
    kwargs.setdefault("progress", lambda _line: None)
    return asyncio.run(dsc.discover(site.start, fetchers, **kwargs))


def full_run(recipe_dict, pages):
    """The recipe on the same fake site, whole site (no sample)."""
    fetcher = FakeFetcher(pages)
    return asyncio.run(run_recipe(load_recipe(recipe_dict), fetcher, progress=lambda _l: None))


def info_of(html, url=f"{HOST}/list/"):
    return parse_page(Page(url, url, 200, html))


def steps(result, step):
    return [f for f in result.findings if f.step == step]


class TestEvidenceForClaude(unittest.TestCase):
    def test_title_is_the_h1_else_the_title_element(self):
        self.assertEqual(info_of("<html><head><title>T</title></head><body><h1> My  Book </h1></body></html>").title, "My Book")
        self.assertEqual(info_of("<html><head><title>Only Title</title></head><body><p>x</p></body></html>").title, "Only Title")
        self.assertEqual(info_of("<p>x</p>").title, "")

    def test_context_is_the_text_around_an_outside_link_and_only_for_those(self):
        info = info_of('<html><body><nav><a href="/about/">About</a></nav><main><div><p>Website: <a href="https://jane-doe-books.test/">Jane</a></p></div></main></body></html>')
        outside = next(l for l in info.links if not l.internal)
        self.assertEqual(outside.context, "Website: Jane")
        self.assertEqual(next(l for l in info.links if l.internal).context, "")

    def test_context_is_cut_to_about_150_characters_around_the_link(self):
        words = " ".join(f"word{i}" for i in range(80))
        info = info_of(f'<html><body><p>{words} <a href="https://jane-doe-books.test/">Jane Doe</a> {words}</p></body></html>')
        context = info.links[0].context
        self.assertLessEqual(len(context), 150)
        self.assertIn("Jane Doe", context)
        before, after = context.split("Jane Doe")
        self.assertGreater(len(before), 40)    # the window is centred on the link, not taken from the start
        self.assertGreater(len(after), 40)


class SiteCase(unittest.TestCase):
    def assertExact(self, site, result):
        """The recipe, run in full on the same site, finds exactly the expected author URLs."""
        self.assertIsNotNone(result.recipe, [u.question for u in result.unsettled])
        run = full_run(result.recipe, site.pages)
        self.assertEqual({a for a, _ in run.rows}, site.authors)
        self.assertEqual(run.ambiguous, [])
        self.assertEqual(run.failed and [f for f in run.failed if "404" not in f[1]], [])


class TestFakeSites(SiteCase):
    def test_a_paged_listing_with_author_website_link_text(self):
        site = sites.paged_site()
        result = discover(site)
        self.assertExact(site, result)
        recipe = result.recipe
        self.assertEqual(recipe["fetcher"], "requests")
        self.assertEqual(recipe["layers"][0]["pagination"], {"type": "path", "template": "{url}page/{n}/"})
        self.assertEqual(recipe["layers"][0]["follow"]["type"], "url")
        self.assertEqual(recipe["extract"]["rule"], {"type": "link_text", "text": "author's website"})
        self.assertEqual(recipe["seeds"], {"urls": [site.start]})
        self.assertEqual(steps(result, "extract")[0].confidence, "high")
        self.assertEqual(steps(result, "layer 1 pagination")[0].confidence, "high")
        self.assertEqual(result.unsettled, [])
        self.assertTrue(result.sample.rows)

    def test_e_books_without_an_author_site_are_not_a_failure(self):
        site = sites.paged_site()
        result = discover(site)
        self.assertEqual(len(site.no_site), 2)
        run = full_run(result.recipe, site.pages)
        self.assertEqual(sorted(run.no_match), sorted(site.no_site))
        self.assertExact(site, result)

    def test_b_offset_pagination_that_repeats_the_last_page_and_a_label(self):
        site = sites.offset_site()
        result = discover(site)
        self.assertExact(site, result)
        recipe = result.recipe
        self.assertEqual(recipe["layers"][0]["pagination"],
                         {"type": "query", "param": "offset", "start": 0, "step": 4, "first_bare": True})
        self.assertEqual(recipe["extract"]["rule"], {"type": "label", "label": "website"})
        self.assertEqual(steps(result, "extract")[0].confidence, "high")

    def test_c_year_page_categories_winners_with_a_year_template(self):
        site = sites.year_site()
        result = discover(site)
        self.assertExact(site, result)
        recipe = result.recipe
        self.assertEqual(len(recipe["layers"]), 2)
        self.assertEqual(recipe["seeds"], {"template": f"{HOST}/{{year}}-award-winners/",
                                           "vars": {"year": {"range": [2024, 2022]}}})
        self.assertEqual(recipe["extract"]["rule"]["type"], "css")
        self.assertIn("p.author-website", recipe["extract"]["rule"]["selector"])
        self.assertEqual(steps(result, "extract")[0].confidence, "medium")
        seeds = steps(result, "seeds")[0]
        self.assertIn("2024, 2023, 2022", seeds.choice)
        self.assertIn("linked from the page", seeds.evidence)

    def test_c_years_found_by_probing_when_the_page_links_no_siblings(self):
        site = sites.year_site()
        for url, html in site.pages.items():
            site.pages[url] = re.sub(r'<ul class="years">.*?</ul>', "", html)
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(result.recipe["seeds"]["vars"], {"year": {"range": [2024, 2022]}})
        self.assertIn("trying neighbouring", steps(result, "seeds")[0].evidence)

    def test_c_one_year_only_keeps_a_plain_seed_url(self):
        site = sites.year_site(years=(2024,))
        for url, html in site.pages.items():
            site.pages[url] = re.sub(r'<ul class="years">.*?</ul>', "", html)
        result = discover(site)
        self.assertEqual(result.recipe["seeds"], {"urls": [site.start]})
        self.assertExact(site, result)

    def test_ordinal_seeds(self):
        pages = sites.static_pages()
        authors = set()
        for edition in (17, 18, 19):
            slugs = [f"e{'abcdef'[i]}-{edition}" for i in range(4)]
            pages[f"{HOST}/{edition}th-annual-finalists/"] = sites.page("Finalists", sites.cards(slugs))
            for i, slug in enumerate(slugs):
                author = f"https://writer-{'abcdef'[i]}-{edition}.test/"
                authors.add(author)
                pages[f"{HOST}/book/{slug}/"] = sites.page(slug, f'<a href="{author}">Author\'s Website</a>')
        site = sites.Site(pages, f"{HOST}/19th-annual-finalists/", authors)
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(result.recipe["seeds"], {
            "template": f"{HOST}/{{edition}}-annual-finalists/",
            "vars": {"edition": {"range": [19, 17], "format": "ordinal"}}})

    def test_d_author_links_on_the_listing_itself(self):
        site = sites.one_layer_site()
        result = discover(site)
        self.assertExact(site, result)
        recipe = result.recipe
        self.assertEqual(recipe["layers"], [])
        self.assertEqual(recipe["extract"]["per_page"], "many")
        self.assertEqual(recipe["extract"]["rule"]["type"], "wraps_img")
        self.assertNotIn("pagination", recipe["extract"])
        # the sponsor strip in the page body is not mistaken for authors
        self.assertFalse({a for a, _ in full_run(recipe, site.pages).rows} & {"https://big-sponsor.test/"})

    def test_d_paginated_one_layer_listing_gets_extract_pagination(self):
        site = sites.one_layer_site(authors_count=12, pages_count=3)
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(result.recipe["extract"]["pagination"], {"type": "path", "template": "{url}page/{n}/"})
        self.assertEqual(steps(result, "extract pagination")[0].confidence, "high")

    def test_f_two_outside_links_with_nothing_to_tell_them_apart(self):
        site = sites.ambiguous_site()
        result = discover(site)
        self.assertIsNone(result.recipe)
        self.assertEqual([u.step for u in result.unsettled], ["extract"])
        self.assertIsNone(result.sample)

    def test_unsettled_extract_lists_every_candidate_of_every_sample(self):
        site = sites.byline_site()
        result = discover(site)
        self.assertIsNone(result.recipe)
        (unsettled,) = result.unsettled
        self.assertEqual(unsettled.step, "extract")
        self.assertEqual(len(unsettled.candidates), len(unsettled.page_urls))
        first = unsettled.candidates[0]
        self.assertEqual(first["kind"], "page_links")
        self.assertEqual(first["page"], unsettled.page_urls[0])
        self.assertEqual(len(first["links"]), 2)
        self.assertIs(first["single"], False)
        self.assertEqual(set(first["links"][0]), {"url", "text", "label", "signature", "context"})
        self.assertEqual(first["title"], "Book Jane Doe")   # the page's <h1>
        by_text = {l["text"]: l for l in first["links"]}
        self.assertIn("Jane Doe", by_text["Jane Doe"]["context"])
        self.assertIn("p.byline > a", by_text["Jane Doe"]["signature"])
        self.assertIn("p.imprint > a", by_text["Quill House"]["signature"])
        self.assertEqual(by_text["Jane Doe"]["url"], sites.author_site(0))

    def test_byline_and_imprint_never_picked_by_css_or_position(self):
        # A css rule `p.byline > a` or `first_external` would be exactly right here, and exactly
        # wrong on a site where the publisher comes first. Nothing is guessed.
        result = discover(sites.byline_site())
        self.assertIsNone(result.recipe)
        self.assertEqual(result.findings[-1].step, "fetcher")   # nothing but the fetcher decision was accepted

    def test_byline_with_labels_gets_a_label_rule(self):
        site = sites.byline_site(labelled=True)
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(result.recipe["extract"]["rule"], {"type": "label", "label": "website"})
        self.assertEqual(steps(result, "extract")[0].confidence, "medium")

    def test_two_outside_links_with_author_link_text_get_a_link_text_rule(self):
        pages = sites.static_pages()
        authors = set()
        slugs = [sites.NAMES[i] for i in range(6)]
        pages[f"{HOST}/books/"] = sites.page("Books", sites.cards(slugs))
        for i, slug in enumerate(slugs):
            authors.add(sites.author_site(i))
            pages[f"{HOST}/book/{slug}/"] = sites.page(slug, (
                f'<p><a href="{sites.publisher_site(i)}">Quill House</a> <a href="{sites.author_site(i)}">Author\'s Website</a></p>'))
        site = sites.Site(pages, f"{HOST}/books/", authors)
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(result.recipe["extract"]["rule"], {"type": "link_text", "text": "author's website"})
        self.assertEqual(steps(result, "extract")[0].confidence, "medium")

    def test_publisher_only_pages_are_not_exported_as_authors(self):
        for inner in (
            lambda i: f'<a href="{sites.publisher_site(i)}">Publisher\'s website</a>',
            lambda i: f'<p class="imprint"><a href="{sites.publisher_site(i)}">{sites.PUBLISHERS[i]}</a></p>',
            lambda i: f'<p class="imprint"><a href="{sites.author_site(i)}">{sites.NAMES[i]}</a></p>',   # really the author's, but nothing says so
            lambda i: f'<p><a href="{sites.publisher_site(i)}">Buy the book</a></p>',
        ):
            result = discover(sites.single_link_site(inner))
            self.assertIsNone(result.recipe)
            (unsettled,) = result.unsettled
            self.assertEqual(unsettled.step, "extract")
            self.assertTrue(all(c["single"] is True and len(c["links"]) == 1 for c in unsettled.candidates))

    def test_single_link_with_a_website_label_gets_a_label_rule(self):
        site = sites.single_link_site(lambda i: f'<p>Website: <a href="{sites.author_site(i)}">{sites.NAMES[i]}</a></p>', authors=True)
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(result.recipe["extract"]["rule"], {"type": "label", "label": "website"})

    def test_single_link_in_an_author_website_paragraph_gets_a_css_rule(self):
        site = sites.single_link_site(
            lambda i: f'<p class="author-website"><a href="{sites.author_site(i)}">{sites.NAMES[i]}</a></p>', authors=True)
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(result.recipe["extract"]["rule"]["type"], "css")
        self.assertEqual(steps(result, "extract")[0].confidence, "medium")

    def test_sponsors_in_the_main_content_of_every_page_are_still_chrome(self):
        site = sites.single_link_site(
            lambda i: f'<p class="author-website"><a href="{sites.author_site(i)}">{sites.NAMES[i]}</a></p>',
            authors=True, sponsors_in_main=True)
        result = discover(site)
        self.assertExact(site, result)
        self.assertNotIn("main-sponsor", str(result.recipe["extract"]))

    def test_an_author_with_several_books_among_the_samples_keeps_the_link(self):
        site = sites.repeated_author_site()
        self.assertEqual(len(site.authors), 3)   # author 0 once
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(result.recipe["extract"]["rule"], {"type": "label", "label": "website"})
        self.assertEqual(steps(result, "extract")[0].confidence, "medium")

    def test_a_publisher_repeated_on_two_of_five_pages_stays_a_candidate(self):
        site = sites.repeated_author_site(publishers_of=[0, 1, 2, 1, 4])
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(result.recipe["extract"]["rule"], {"type": "label", "label": "website"})

    def test_g_home_page_without_a_list(self):
        site = sites.plain_home_site()
        result = discover(site)
        self.assertIsNone(result.recipe)
        (unsettled,) = result.unsettled
        self.assertEqual(unsettled.step, "structure")
        self.assertEqual(unsettled.page_urls, [site.start])
        for cand in unsettled.candidates:
            self.assertEqual(cand["kind"], "group")
            self.assertTrue({"signature", "template", "size", "in_chrome", "examples", "reason"} <= set(cand))

    def test_h_js_shell_from_requests_and_full_page_from_the_browser(self):
        site = sites.paged_site()
        requests_fetcher = FakeFetcher({site.start: sites.js_shell()})
        browser = FakeFetcher(site.pages)
        result = discover(site, {"requests": requests_fetcher, "browser": browser})
        self.assertExact(site, result)
        self.assertEqual(result.recipe["fetcher"], "browser")
        self.assertIn("browser", steps(result, "fetcher")[0].choice)
        self.assertEqual(requests_fetcher.fetched, [site.start])   # the shell was fetched once, nothing else

    def test_a_complete_page_from_requests_never_starts_the_browser(self):
        site = sites.paged_site()
        browser = FakeFetcher(site.pages)
        result = discover(site, {"requests": FakeFetcher(site.pages), "browser": browser})
        self.assertEqual(result.recipe["fetcher"], "requests")
        self.assertEqual(browser.fetched, [])

    def test_a_small_page_where_the_browser_sees_no_more_stays_with_requests(self):
        pages = {f"{HOST}/": "<html><body><p>Hi</p></body></html>"}
        site = sites.Site(pages, f"{HOST}/")
        browser = FakeFetcher(pages)
        result = discover(site, {"requests": FakeFetcher(pages), "browser": browser})
        self.assertEqual(steps(result, "fetcher")[0].choice, "fetch with plain requests")
        self.assertEqual(browser.fetched, [f"{HOST}/"])

    def test_requests_failure_falls_back_to_the_browser(self):
        site = sites.paged_site()
        failing = FakeFetcher(errors={site.start: FetchError("HTTP 403", status=403)})
        result = discover(site, {"requests": failing, "browser": FakeFetcher(site.pages)})
        self.assertEqual(result.recipe["fetcher"], "browser")
        self.assertIn("HTTP 403", steps(result, "fetcher")[0].evidence)

    def test_start_page_cannot_be_fetched(self):
        result = discover(sites.paged_site(), {"requests": FakeFetcher()})
        self.assertIsNone(result.recipe)
        self.assertEqual(result.unsettled[0].step, "fetch")
        self.assertEqual(result.unsettled[0].candidates[0]["kind"], "error")

    def test_only_a_browser_fetcher_is_used_for_everything(self):
        site = sites.paged_site()
        browser = FakeFetcher(site.pages)
        result = discover(site, {"browser": browser})
        self.assertEqual(result.recipe["fetcher"], "browser")
        self.assertExact(site, result)

    def test_i_budget_exceeded(self):
        site = sites.paged_site()
        fetcher = FakeFetcher(site.pages)
        result = discover(site, {"requests": fetcher}, max_fetches=3)
        self.assertIsNone(result.recipe)
        (unsettled,) = result.unsettled
        self.assertEqual(unsettled.step, "budget")
        self.assertEqual(unsettled.candidates, [{"kind": "budget", "fetched": 3, "max_fetches": 3}])
        self.assertEqual(len(fetcher.fetched), 3)

    def test_budget_exceeded_during_the_sample_run_gives_no_recipe(self):
        site = sites.paged_site()
        probe = FakeFetcher(site.pages)
        discover(site, {"requests": probe})
        result = discover(site, max_fetches=len(probe.fetched) - 1)
        self.assertIsNone(result.recipe)
        self.assertEqual(result.unsettled[0].step, "budget")

    def test_no_url_is_fetched_twice_during_discovery_and_sample(self):
        for site in (sites.paged_site(), sites.year_site(), sites.offset_site(), sites.one_layer_site(pages_count=2)):
            fetcher = FakeFetcher(site.pages)
            result = discover(site, {"requests": fetcher})
            self.assertIsNotNone(result.recipe)
            self.assertEqual(len(fetcher.fetched), len(set(fetcher.fetched)), site.start)

    def test_unverified_pagination_is_recorded_with_low_confidence(self):
        site = sites.paged_site()
        del site.pages[f"{HOST}/books/page/2/"]
        result = discover(site)
        (finding,) = steps(result, "layer 1 pagination")
        self.assertEqual(finding.confidence, "low")
        self.assertIn("unverified", finding.choice)
        self.assertEqual(result.recipe["layers"][0]["pagination"]["type"], "path")

    def test_recipe_carries_a_discovery_section(self):
        result = discover(sites.paged_site(), name="demo")
        section = result.recipe["discovery"]
        self.assertEqual(result.recipe["name"], "demo")
        self.assertEqual(result.recipe["site"], HOST)
        self.assertEqual(section["seed_url"], f"{HOST}/books/")
        self.assertEqual(section["fetcher"], "requests")
        self.assertIs(section["llm_used"], False)
        self.assertRegex(section["date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(section["sample"]["rows"], len(result.sample.rows))
        self.assertEqual(set(section["findings"][0]), {"step", "choice", "evidence", "confidence"})
        load_recipe(result.recipe)

    def test_name_is_derived_from_the_host(self):
        self.assertEqual(dsc.derive_name("https://www.the-book.fest/x"), "the_book")
        self.assertEqual(dsc.derive_name("https://store.momschoiceawards.com/"), "momschoiceawards")
        self.assertEqual(dsc.derive_name("https://news.naiwe.org/x"), "naiwe")
        self.assertEqual(dsc.derive_name("https://www.shop.book-fest.test/"), "book_fest")
        self.assertEqual(dsc.derive_name("https://shop.test/"), "shop")          # only one label follows
        self.assertEqual(dsc.derive_name("https://books.award.test/"), "books")  # not a generic subdomain
        self.assertEqual(discover(sites.paged_site()).recipe["name"], "award")

    def test_samples_option_limits_the_sample_run(self):
        site = sites.paged_site()
        result = discover(site, max_samples=3)
        self.assertEqual(len(result.sample.rows), 3)

    def test_a_site_whose_pages_are_all_chrome_is_not_guessed(self):
        # five books, none of them with an author site: only sponsors and socials anywhere
        site = sites.paged_site(books=5, per_page=5, without_site=(0, 1, 2, 3, 4))
        result = discover(site)
        self.assertIsNone(result.recipe)
        self.assertEqual(result.unsettled[0].step, "structure")

    def test_zero_rows_in_the_sample_is_a_low_finding(self):
        d = dsc._Discoverer(HOST, {"requests": FakeFetcher()}, "x", 5, 80, print)
        d._judge_sample(RunResult(pages_fetched=4))
        self.assertEqual((d.findings[0].step, d.findings[0].confidence), ("verify", "low"))
        self.assertIn("no author URLs", d.findings[0].choice)

    def test_sponsors_repeated_on_other_pages_are_not_authors(self):
        # a one-layer listing whose body also has a strip of 4 sponsor links shown on the nav pages too
        site = sites.one_layer_site(authors_count=3)
        strip = '<div class="strip">' + "".join(f'<a href="https://sponsor-{i}.test/">S{i}</a>' for i in "abcd") + "</div>"
        for url in list(site.pages):
            if url.endswith("/about/") or url.endswith("/enter/"):
                site.pages[url] = site.pages[url].replace("<main>", "<main>" + strip)
        site.pages[site.start] = site.pages[site.start].replace("<main>", "<main>" + strip)
        result = discover(site)
        self.assertExact(site, result)


class TestSiteMenus(SiteCase):
    def test_a_menu_on_every_page_does_not_outrank_the_list_on_the_start_page(self):
        site = sites.menu_shop_site()
        fetcher = FakeFetcher(site.pages)
        result = discover(site, {"requests": fetcher})
        self.assertExact(site, result)
        self.assertEqual(result.recipe["layers"][0]["follow"]["type"], "url")
        self.assertEqual(len(result.recipe["layers"]), 1)
        # only the samples that show it is a menu, never the whole store
        self.assertLessEqual(sum("/category/" in u for u in fetcher.fetched), 5)
        self.assertFalse([u for u in fetcher.fetched if "/item/" in u])
        run = FakeFetcher(site.pages)
        asyncio.run(run_recipe(load_recipe(result.recipe), run, progress=lambda _l: None))
        self.assertFalse([u for u in run.fetched if "/category/" in u or "/item/" in u])

    def test_a_menu_that_is_the_only_path_is_still_used(self):
        site = sites.menu_only_site()
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(len(result.recipe["layers"]), 2)


class TestDuplicateOutsideLinks(SiteCase):
    def test_the_occurrence_that_names_the_author_is_the_one_kept(self):
        for first, second in (("Website", "Publisher/Creator"), ("Publisher/Creator", "Website")):
            site = sites.single_link_site(lambda i: "".join(
                f'<p>{label}: <a href="{sites.author_site(i)}">{sites.NAMES[i]}-books.test</a></p>'
                for label in (first, second)), authors=True)
            result = discover(site)
            self.assertExact(site, result)
            self.assertEqual(result.recipe["extract"]["rule"], {"type": "label", "label": "website"})


class TestDeriveExtract(unittest.TestCase):
    def pages(self, bodies):
        infos = [info_of(f"<html><body>{b}</body></html>", f"{HOST}/book/{i}/") for i, b in enumerate(bodies)]
        cands = [[l for l in i.links if not l.internal] for i in infos]
        return infos, cands

    def test_one_outside_link_per_page_without_a_telling_signal_is_not_guessed(self):
        sponsor = "https://big-sponsor.test/"
        infos, _ = self.pages([
            f'<p><a href="{sponsor}">S</a></p><div class="alpha"><a href="{sites.author_site(0)}">One</a></div>',
            f'<p><a href="{sponsor}">S</a></p><section class="beta"><span><a href="{sites.author_site(1)}">Two</a></span></section>',
            f'<article class="gamma"><b><a href="{sites.author_site(2)}">Three</a></b></article>',
        ])
        cands = [[l for l in i.links if l.url != sponsor] for i in infos]
        self.assertIsNone(derive_extract(infos, cands, [sponsor], "award.test", multi=False))
        # position is never a rule, not even with labels from stage 3: the last resort is a url rule
        rule, confidence, _ = derive_extract(infos, cands, [sponsor], "award.test", multi=False, labelled=True)
        self.assertEqual((rule, confidence), ({"type": "url", "exclude_urls": [sponsor]}, "low"))

    def test_first_external_is_gone_from_discovery(self):
        source = open(dsc.__file__, encoding="utf-8").read()
        self.assertNotIn('"first_external"', source)

    def test_text_that_is_the_url_itself_is_no_link_text_rule(self):
        infos, cands = self.pages([f'<p><a href="https://a-{i}.test/">a-{i}.test</a></p>' for i in range(3)])
        self.assertIsNone(derive_extract(infos, cands, [], "award.test", multi=False))
        rule, _, _ = derive_extract(infos, cands, [], "award.test", multi=False, labelled=True)
        self.assertEqual(rule["type"], "css")   # labelled: anything that selects exactly the labelled links

    def test_a_css_rule_needs_an_author_class_in_its_signature(self):
        infos, cands = self.pages([f'<p class="author-website"><a href="{sites.author_site(i)}">N{i}</a></p>' for i in range(3)])
        rule, confidence, _ = derive_extract(infos, cands, [], "award.test", multi=False)
        self.assertEqual((rule["type"], confidence), ("css", "medium"))
        self.assertIn("p.author-website", rule["selector"])
        infos, cands = self.pages([f'<p class="details"><a href="{sites.author_site(i)}">N{i}</a></p>' for i in range(3)])
        self.assertIsNone(derive_extract(infos, cands, [], "award.test", multi=False))

    def test_never_a_feature_with_a_non_author_word(self):
        for klass, text in (("imprint", "N{i}"), ("store-link", "N{i}"), ("x{i}", "Buy the book"), ("x{i}", "Publisher's website")):
            infos, cands = self.pages([f'<p class="{klass.format(i='abc'[i])}"><a href="{sites.author_site(i)}">{text.format(i=i)}</a></p>' for i in range(3)])
            rule, _, _ = derive_extract(infos, cands, [], "award.test", multi=False, labelled=True)
            self.assertEqual(rule, {"type": "url"}, (klass, text))
            self.assertIsNone(derive_extract(infos, cands, [], "award.test", multi=False))

    def test_labelled_css_is_allowed_with_several_sites_per_page(self):
        both = lambda i: (f'<p class="imprint"><a href="{sites.publisher_site(i)}">P{i}</a></p>'
                          f'<p class="byline"><a href="{sites.author_site(i)}">A{i}</a></p>')
        infos, _ = self.pages([both(i) for i in range(3)])
        chosen = [[l for l in i.links if "byline" in l.signature] for i in infos]   # what Claude labelled
        self.assertIsNone(derive_extract(infos, chosen, [], "award.test", multi=True))
        rule, confidence, _ = derive_extract(infos, chosen, [], "award.test", multi=True, labelled=True)
        self.assertEqual((rule["type"], confidence), ("css", "medium"))
        self.assertIn("p.byline", rule["selector"])

    def test_chrome_needs_a_chrome_region_or_every_page(self):
        def info(i, body):
            return info_of(f"<body>{body}</body>", f"{HOST}/book/{i}/")
        pub = sites.publisher_site(9)
        foot = '<footer><a href="https://s.test/">S</a></footer>'
        infos = [
            info(0, f'{foot}<p><a href="{pub}">P</a></p><p><a href="{sites.author_site(0)}">A</a></p>'),
            info(1, f'{foot}<p><a href="{sites.author_site(1)}">A</a></p>'),
            info(2, f'{foot}<p><a href="{pub}">P</a></p><p><a href="{sites.author_site(0)}">A</a></p>'),
            info(3, f'{foot}<p><a href="{sites.author_site(3)}">A</a></p>'),
        ]
        self.assertEqual(dsc.sample_chrome(infos), {dsc.page_key("https://s.test/")})   # repeated author/publisher stay candidates
        everywhere = [info(i, '<main><div><a href="https://main-sponsor.test/">S</a></div></main>') for i in range(3)]
        self.assertEqual(dsc.sample_chrome(everywhere), {dsc.page_key("https://main-sponsor.test/")})
        self.assertEqual(dsc.sample_chrome(everywhere[:2]), set())   # two pages are not "all" (needs >= 3)

    def test_a_rule_must_select_nothing_on_pages_without_a_candidate(self):
        infos, cands = self.pages([
            f'<p><a href="{sites.author_site(0)}">Website</a></p>',
            f'<p><a href="{sites.author_site(1)}">Website</a></p>',
            '<p>no site here</p>',
        ])
        rule, _, evidence = derive_extract(infos, cands, [], "award.test", multi=False)
        self.assertEqual(rule, {"type": "link_text", "text": "website"})
        self.assertIn("1 have none", evidence)

    def test_several_sites_only_a_link_text_or_label_in_the_word_list_may_decide(self):
        both = lambda i, text: (f'<p class="a"><a href="{sites.publisher_site(i)}">Pub {i}</a></p>'
                                f'<p class="b"><a href="{sites.author_site(i)}">{text}</a></p>')
        infos, cands = self.pages([both(i, "Website") for i in range(3)])
        rule, confidence, _ = derive_extract(infos, cands, [], "award.test", multi=True)
        self.assertEqual((rule["type"], confidence), ("link_text", "medium"))
        infos, cands = self.pages([both(i, f"Author {i} Name") for i in range(3)])
        self.assertIsNone(derive_extract(infos, cands, [], "award.test", multi=True))
        self.assertIn("website", AUTHOR_LINK_WORDS)

    def test_several_sites_a_label_outside_the_list_is_not_enough(self):
        infos, cands = self.pages([
            f'<p>By <a href="{sites.author_site(i)}">N{i}</a></p><p>Imprint <a href="{sites.publisher_site(i)}">P{i}</a></p>'
            for i in range(3)])
        self.assertIsNone(derive_extract(infos, cands, [], "award.test", multi=True))


class TestPageModel(unittest.TestCase):
    HTML = """<html><body class="home page-template-12">
    <header><nav class="main-menu primary"><ul><li class="item"><a href="/about/">About</a></li></ul></nav></header>
    <div class="grid"><article class="card post-123 type_book"><h3><a href="/book/x/?utm_source=a">X</a></h3>
      <a class="odd:name" href="https://jane-doe-books.test/#top"><img src="a.png"></a>
      <a href="mailto:a@b.test">m</a><a href="#top">t</a></article></div>
    <article><header><a href="/book/inner/">Inner</a></header></article>
    <footer><a href="/privacy/">Privacy</a></footer><div role="navigation"><a href="/x/">x</a></div></body></html>"""

    def setUp(self):
        self.info = info_of(self.HTML, f"{HOST}/list/")
        self.by_url = {l.url: l for l in self.info.links}

    def test_links_are_normalised_like_the_engine_does(self):
        self.assertEqual(set(self.by_url), {
            f"{HOST}/about/", f"{HOST}/book/x/", "https://jane-doe-books.test/", f"{HOST}/book/inner/",
            f"{HOST}/privacy/", f"{HOST}/x/"})
        self.assertEqual(self.info.anchors, 8)

    def test_signature_is_three_ancestors_with_sorted_classes_without_digit_classes(self):
        self.assertEqual(self.by_url[f"{HOST}/book/x/"].signature, "div.grid > article.card.type_book > h3 > a")
        # the odd class name is left out, the selector stays usable
        sig = self.by_url["https://jane-doe-books.test/"].signature
        self.assertEqual(sig, "body.home > div.grid > article.card.type_book > a")
        for link in self.info.links:
            self.assertTrue(dsc._css_valid(link.signature), link.signature)
        self.assertEqual(self.by_url[f"{HOST}/about/"].signature, "nav.main-menu.primary > ul > li.item > a")

    def test_signature_of_a_shallow_anchor(self):
        info = info_of('<a href="/a/">x</a>')
        self.assertEqual(info.links[0].signature, "a")

    def test_internal_wraps_img_and_chrome(self):
        self.assertTrue(self.by_url[f"{HOST}/about/"].internal)
        self.assertFalse(self.by_url["https://jane-doe-books.test/"].internal)
        self.assertTrue(self.by_url["https://jane-doe-books.test/"].wraps_img)
        chrome = {l.url for l in self.info.links if l.in_chrome_region}
        self.assertEqual(chrome, {f"{HOST}/about/", f"{HOST}/privacy/", f"{HOST}/x/"})   # nav, footer, role=navigation
        self.assertFalse(self.by_url[f"{HOST}/book/inner/"].in_chrome_region)             # header of an article

    def test_label_is_read_with_the_rules_helper(self):
        info = info_of('<p><strong>Website:</strong> <a href="https://jane-doe-books.test/">j</a></p>')
        self.assertEqual(info.links[0].label, "website")

    def test_an_empty_mount_point_is_noticed(self):
        self.assertTrue(info_of(sites.js_shell()).empty_mount)
        self.assertFalse(self.info.empty_mount)

    def test_award_site_defaults_to_the_page_site(self):
        info = parse_page(Page("https://www.award.test/", "https://www.award.test/", 200,
                               '<a href="https://award.test/x">x</a><a href="https://store.award.test/y">y</a>'))
        self.assertTrue(all(l.internal for l in info.links))


class FakeAsker:
    """Records what it is asked; picks the first link whose URL holds `target` for the structure question."""
    model = "fake"

    def __init__(self, target="2nd-annual-winners"):
        self.target, self.asked = target, []

    async def author_links(self, unsettled):
        self.asked.append("extract")
        return dsc.ExtractAnswer(None, "", "no labels")

    async def listing_link(self, unsettled):
        self.asked.append("structure")
        links = next(c for c in unsettled.candidates if c.get("kind") == "links")["links"]
        index = next(i for i, l in enumerate(links) if self.target in l["url"])
        return dsc.StructureAnswer(links[index]["url"], index, "")


class TestEntriesWithTheirOwnClasses(SiteCase):
    def test_entries_that_differ_only_by_class_are_one_list(self):
        site = sites.category_site()
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(result.recipe["extract"]["per_page"], "many")

    def test_a_few_entries_sharing_a_category_do_not_become_the_list(self):
        site = sites.category_site(shared=4)      # 4 of 12 would be a clear list of their own
        self.assertExact(site, discover(site))

    def test_two_categories_of_the_same_size_do_not_hide_the_list(self):
        html = "".join(sites.entry_card(sites.author_site(i), "ab"[i % 2]) for i in range(8))
        group = dsc.best_outside_group(info_of(sites.page("x", html)))
        self.assertIsNotNone(group)
        self.assertEqual(len(group.sites), 8)

    def test_a_sponsor_entry_is_never_collected(self):
        extra = sites.entry_card("https://house-sponsor.test/", "sponsor")
        site = sites.category_site(extra=extra)
        result = discover(site)
        if result.recipe is not None:             # guessing nothing is fine; taking the sponsor is not
            rows = {a for a, _ in full_run(result.recipe, site.pages).rows}
            self.assertNotIn("https://house-sponsor.test/", rows)
        group = dsc.best_outside_group(info_of(site.pages[site.start]))
        self.assertNotIn("house-sponsor.test", group.sites if group else set())

    def test_an_exact_list_keeps_its_group(self):
        site = sites.one_layer_site()
        group = dsc.best_outside_group(info_of(site.pages[site.start]))
        self.assertEqual(group.signature, "main > div.grid > div.card > a")
        self.assertEqual(len(group.sites), 12)

    def test_a_menu_of_mixed_pages_asks_for_the_list_not_for_a_link_per_page(self):
        site = sites.category_site()
        site.start = f"{HOST}/"
        asker = FakeAsker()
        result = discover(site, ask=asker)
        self.assertEqual(asker.asked, ["structure"])
        self.assertExact(site, result)

    def test_book_pages_with_several_outside_links_still_ask_per_page(self):
        site = sites.byline_site()
        asker = FakeAsker()
        discover(site, ask=asker)
        self.assertEqual(asker.asked, ["extract"])

    def test_book_pages_with_a_block_of_outside_links_still_ask_per_page(self):
        site = sites.byline_site()
        for i in range(6):
            url = f"{HOST}/book/{sites.NAMES[i]}/"
            block = '<ul class="more">' + "".join(f'<li class="m"><a href="https://b{i}-{n}.test/">Read</a></li>' for n in range(6)) + "</ul>"
            site.pages[url] = site.pages[url].replace("</main>", block + "</main>")
        for i in range(0, 6, 2):                  # not on most pages, or the block itself is the list
            url = f"{HOST}/book/{sites.NAMES[i]}/"
            site.pages[url] = re.sub(r'<ul class="more">.*?</ul>', "", site.pages[url])
        asker = FakeAsker()
        discover(site, ask=asker)
        self.assertEqual(asker.asked, ["extract"])


class TestShapes(unittest.TestCase):
    def test_url_template(self):
        self.assertEqual(url_template("https://a.test/book/jane-doe-2/"), "/book/*")
        self.assertEqual(url_template("https://a.test/2024/category/x"), "/{n}/category/*")
        self.assertEqual(url_template("https://a.test/winner/2024-jane"), "/winner/*")
        self.assertEqual(url_template("https://a.test/"), "/")
        self.assertEqual(url_template("https://a.test/jane"), "/*")
        self.assertEqual(url_template("https://a.test/product?id=5&x=1"), "/product?id&x")

    def test_template_regex_matches_what_the_template_describes(self):
        rx = re.compile(dsc._template_regex("award.test", "/{n}/category/*"))
        self.assertTrue(rx.search("https://www.award.test/2024/category/fiction/"))
        self.assertFalse(rx.search("https://award.test/2024/category/fiction/more"))
        rx = re.compile(dsc._template_regex("award.test", "/product?id"))
        self.assertTrue(rx.search("https://award.test/product?x=1&id=5"))
        self.assertFalse(rx.search("https://award.test/product"))

    def test_spread(self):
        self.assertEqual(spread([1, 2, 3], 5), [1, 2, 3])
        self.assertEqual(spread(list(range(10)), 5), [0, 2, 4, 7, 9])
        self.assertEqual(spread(list(range(10)), 1), [0])

    def test_item_groups_rank_content_before_chrome_and_skip_paging_and_self(self):
        items = "".join(f'<li><a href="/book/b{"abcdef"[i]}/">B</a></li>' for i in range(4))
        html = f"""<nav><a href="/a/">A</a><a href="/b/">B</a><a href="/c/">C</a><a href="/d/">D</a><a href="/e/">E</a></nav>
        <ul class="list">{items}</ul><div class="pager"><a href="/list/page/2/">2</a><a href="/list/page/3/">3</a>
        <a href="/list/page/4/">4</a><a href="/list/?paged=5">5</a></div><a href="/list/">self</a>"""
        groups = item_groups(info_of(html))
        self.assertEqual([(g.template, g.chrome, g.size) for g in groups], [("/book/*", False, 4), ("/*", True, 5)])
        self.assertEqual(item_groups(info_of(html), exclude={dsc.page_key(f"{HOST}/book/ba/")})[0].size, 3)

    def test_item_groups_need_three_distinct_urls(self):
        html = '<ul><li><a href="/book/a/">A</a></li><li><a href="/book/a/">A</a></li><li><a href="/book/b/">B</a></li></ul>'
        self.assertEqual(item_groups(info_of(html)), [])


class TestPaginationDetection(unittest.TestCase):
    def cands(self, html, url=f"{HOST}/list/"):
        return pagination_candidates(info_of(html, url))

    def test_a_path(self):
        (c,) = self.cands('<a href="/list/page/2/">2</a><a href="/list/page/3/">3</a>')
        self.assertEqual((c.pagination, c.next_url, c.kind),
                         ({"type": "path", "template": "{url}page/{n}/"}, f"{HOST}/list/page/2/", "path"))

    def test_a_path_without_the_trailing_slash_on_the_page(self):
        (c,) = self.cands('<a href="/list/page/2/">2</a>', f"{HOST}/list")
        self.assertEqual(c.kind, "path")

    def test_b_query_page_parameters(self):
        for param in ("page", "paged", "pg", "p"):
            (c,) = self.cands(f'<a href="/list/?{param}=2">2</a>')
            self.assertEqual(c.pagination, {"type": "query", "param": param, "start": 1, "step": 1, "first_bare": True})
            self.assertEqual(c.next_url, f"{HOST}/list/?{param}=2")

    def test_b_keeps_the_pages_other_query_parameters(self):
        (c,) = self.cands('<a href="/list/?cat=7&page=2">2</a>', f"{HOST}/list/?cat=7")
        self.assertEqual(c.pagination["param"], "page")

    def test_c_offset_with_extra_parameters(self):
        (c,) = self.cands('<a href="/list/?offset=200&limit=100">3</a><a href="/list/?offset=100&limit=100">2</a>')
        self.assertEqual(c.pagination, {"type": "query", "param": "offset", "start": 0, "step": 100,
                                        "extra": {"limit": "100"}})   # the smaller offset is page 2
        self.assertEqual(c.next_url, f"{HOST}/list/?offset=100&limit=100")

    def test_c_start_without_extra_parameters_keeps_the_first_page_bare(self):
        (c,) = self.cands('<a href="/list/?start=12">2</a>')
        self.assertEqual(c.pagination, {"type": "query", "param": "start", "start": 0, "step": 12, "first_bare": True})

    def test_c_offset_zero_is_not_a_next_page(self):
        self.assertEqual(self.cands('<a href="/list/?offset=0">1</a>'), [])

    def test_d_rel_next(self):
        (c,) = self.cands('<a rel="next nofollow" href="/list/more-books/">x</a>')
        self.assertEqual(c.pagination, {"type": "next", "rule": {"type": "css", "selector": "a[rel~=next]"}})
        self.assertEqual(c.kind, "rel")

    def test_e_next_text(self):
        for text in ("Next", "Next page", "Older posts", "Older Entries", "Next ›", "NEXT »"):
            (c,) = self.cands(f'<a href="/list/more/">{text}</a>')
            self.assertEqual(c.pagination["type"], "next")
            self.assertEqual(c.pagination["rule"]["type"], "link_text")
            self.assertIn(c.pagination["rule"]["text"], ("next", "next page", "older posts", "older entries"))

    def test_e_a_bare_arrow_is_a_css_rule_never_a_link_text_rule(self):
        (c,) = self.cands('<div class="pager"><a href="/list/more/">&rsaquo;</a></div>')
        self.assertEqual(c.pagination["rule"]["type"], "css")
        self.assertEqual(c.kind, "arrow")

    def test_external_and_unrelated_links_give_nothing(self):
        self.assertEqual(self.cands('<a href="https://x.test/list/page/2/">2</a><a href="/other/?page=2">2</a>'), [])

    def test_order_is_a_then_b_then_c_then_d_then_e(self):
        kinds = [c.kind for c in self.cands(
            '<a href="/list/page/2/">2</a><a href="/list/?page=2">2</a><a href="/list/?offset=5">3</a>'
            '<a rel="next" href="/list/page/2/">n</a><a href="/list/page/2/">Next</a>')]
        self.assertEqual(kinds, ["path", "query", "offset", "rel", "text"])


class TestVerificationOfPagination(SiteCase):
    def test_next_link_pagination_is_verified_and_walks_the_whole_listing(self):
        pages = sites.static_pages()
        authors = set()
        n_pages = 3
        for p in range(n_pages):
            slugs = [f"{sites.NAMES[p * 4 + i]}" for i in range(4)]
            nxt = f'<a class="more" href="/books/{p + 2}.html">Older posts</a>' if p + 1 < n_pages else ""
            url = f"{HOST}/books/" if p == 0 else f"{HOST}/books/{p + 1}.html"
            pages[url] = sites.page("Books", sites.cards(slugs) + nxt)
            for s in slugs:
                i = sites.NAMES.index(s)
                authors.add(sites.author_site(i))
                pages[f"{HOST}/book/{s}/"] = sites.page(s, f'<a href="{sites.author_site(i)}">Author\'s Website</a>')
        site = sites.Site(pages, f"{HOST}/books/", authors)
        result = discover(site)
        self.assertExact(site, result)
        self.assertEqual(result.recipe["layers"][0]["pagination"],
                         {"type": "next", "rule": {"type": "link_text", "text": "older posts"}})


class TestSeedHelpers(unittest.TestCase):
    def test_year_in_a_segment_or_inside_one(self):
        for url, template in (
            ("https://a.test/books-spring-2024/", "https://a.test/books-spring-{year}/"),
            ("https://a.test/2023-award-winners", "https://a.test/{year}-award-winners"),
            ("https://a.test/winners/2021/", "https://a.test/winners/{year}/"),
        ):
            token = find_token(url)
            self.assertEqual((token.kind, token.template), ("year", template), url)

    def test_year_outside_the_plausible_range_is_ignored(self):
        self.assertIsNone(find_token("https://a.test/winners/1999/"))
        self.assertIsNone(find_token("https://a.test/winners/2199/"))
        self.assertIsNone(find_token("https://a.test/id-120245/"))     # digits that only contain a year
        self.assertIsNotNone(find_token("https://a.test/winners/2027/"))  # next year is fine (today is 2026)

    def test_ordinal(self):
        token = find_token("https://a.test/19th-annual-finalists")
        self.assertEqual((token.kind, token.var, token.value), ("ordinal", "edition", 19))
        self.assertEqual(token.render(21), "https://a.test/21st-annual-finalists")
        self.assertIsNone(find_token("https://a.test/19st-annual"))   # not a real ordinal

    def test_sibling_values_match_the_exact_shape_only(self):
        url = "https://a.test/books-spring-2024/"
        token = find_token(url)
        info = info_of('<a href="/books-spring-2023/">23</a><a href="/books-spring-2022">22</a>'
                       '<a href="/books-fall-2021/">21</a><a href="/books-spring-2020/?x=1">20</a>'
                       '<a href="https://other.test/books-spring-2019/">19</a><a href="/books-spring-1999/">99</a>', url)
        self.assertEqual(sibling_values(info, token, url), [2022, 2023])

    def test_a_second_varying_token_is_reported(self):
        url = "https://a.test/books-spring-2024/"
        token = find_token(url)
        info = info_of('<a href="/books-fall-2024/">f</a><a href="/books-spring-2023/">s</a><a href="/about/">a</a>', url)
        self.assertEqual(second_token(info, token, url), ["books-fall-2024"])

    def test_second_token_shows_up_in_the_findings(self):
        site = sites.year_site(years=(2024, 2023))
        site.pages[f"{HOST}/2024-award-winners/"] = site.pages[f"{HOST}/2024-award-winners/"].replace(
            "</ul>", '<li><a href="/2024-award-finalists/">F</a></li></ul>', 1)
        result = discover(site)
        # a different word in the same position; the year template is still found
        self.assertTrue(result.recipe)
        self.assertEqual([f.confidence for f in steps(result, "seeds")][-1:], ["low"])


class TestCachingFetcher(unittest.TestCase):
    def test_each_url_once_failures_too_and_counted(self):
        inner = FakeFetcher({"https://a.test/1": "x"})
        budget = FetchBudget(10)
        cache = CachingFetcher(inner, budget)

        async def go():
            await asyncio.gather(cache.fetch("https://a.test/1"), cache.fetch("https://a.test/1"))
            await cache.fetch("https://a.test/1")
            for _ in range(2):
                with self.assertRaises(FetchError) as caught:
                    await cache.fetch("https://a.test/missing")
                self.assertEqual(caught.exception.status, 404)
        asyncio.run(go())
        self.assertEqual(inner.fetched, ["https://a.test/1", "https://a.test/missing"])
        self.assertEqual(budget.used, 2)

    def test_budget_is_shared_and_cache_hits_are_free(self):
        inner = FakeFetcher({f"https://a.test/{i}": "x" for i in range(5)})
        cache = CachingFetcher(inner, FetchBudget(2))

        async def go():
            await cache.fetch("https://a.test/0")
            await cache.fetch("https://a.test/1")
            await cache.fetch("https://a.test/0")
            with self.assertRaises(dsc.BudgetExceeded):
                await cache.fetch("https://a.test/2")
        asyncio.run(go())
        self.assertEqual(len(inner.fetched), 2)

    def test_close_leaves_the_inner_fetcher_to_its_owner(self):
        inner = FakeFetcher()
        asyncio.run(CachingFetcher(inner).close())
        self.assertFalse(inner.closed)

    def test_lazy_fetcher_creates_the_real_one_on_first_use_and_closes_it(self):
        made = []
        lazy = dsc.LazyFetcher(lambda: made.append(FakeFetcher({"https://a.test/": "x"})) or made[-1])

        async def go():
            await lazy.close()           # nothing made yet, nothing to close
            self.assertEqual(made, [])
            await lazy.fetch("https://a.test/")
            await lazy.close()
        asyncio.run(go())
        self.assertEqual(len(made), 1)
        self.assertTrue(made[0].closed)


class TestMakeFetchers(unittest.TestCase):
    def test_modes(self):
        from unittest.mock import patch
        with patch.object(dsc, "make_fetcher", side_effect=lambda kind, c, d: f"<{kind}>") as make:
            self.assertEqual(dsc.make_fetchers(True), {"browser": "<browser>"})
            self.assertEqual(dsc.make_fetchers(False), {"requests": "<requests>"})
            both = dsc.make_fetchers(None)
        self.assertEqual(set(both), {"requests", "browser"})
        self.assertIsInstance(both["browser"], dsc.LazyFetcher)
        self.assertEqual([c.args[0] for c in make.call_args_list], ["browser", "requests", "requests"])


class TestArguments(unittest.TestCase):
    def test_bad_url_and_no_fetchers(self):
        with self.assertRaises(ValueError):
            asyncio.run(dsc.discover("ftp://x.test/", {"requests": FakeFetcher()}))
        with self.assertRaises(ValueError):
            asyncio.run(dsc.discover("https://x.test/", {}))

    def test_group_dataclass_exposes_size(self):
        self.assertEqual(Group("a", "/x/*", [object()] * 3, False).size, 3)


if __name__ == "__main__":
    unittest.main()
