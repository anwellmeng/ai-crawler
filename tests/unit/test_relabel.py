"""Corrections as labels: page_candidates, relabel (detail pages and listings), judge_sample. Offline; no Claude."""

import asyncio
import unittest

from author_crawler.scrapers import discover as dsc
from author_crawler.scrapers.discover import Relabel, judge_sample, page_candidates, parse_page, relabel
from author_crawler.scrapers.engine import RunResult, run_recipe
from author_crawler.scrapers.fetch import Page
from author_crawler.scrapers.recipe import load_recipe
from tests import sites
from tests.fakes import FakeFetcher

HOST = sites.HOST
BOOKS = f"{HOST}/books/"
SHARED = "Visit the author"


def book_url(i):
    return f"{HOST}/book/{sites.NAMES[i]}/"


def book_site(shared_text=True, mixed_from=4, books=6, hide=None, none_text=None):
    """Books 0..mixed_from-1 have the author in p.byline and the publisher in p.imprint; the later ones have the
    publisher in p.byline and the author in p.credit, so a rule on p.byline is wrong on them.
    `none_text`: {index: text} to give an author link another text."""
    pages = sites.static_pages()
    pages[BOOKS] = sites.page("Books", "<h1>Books</h1>" + sites.cards([sites.NAMES[i] for i in range(books)]))
    for i in range(books):
        author, publisher = sites.author_site(i), sites.publisher_site(i)
        text = (none_text or {}).get(i) or (SHARED if shared_text else sites.NAMES[i].replace("-", " ").title())
        if i < mixed_from:
            body = (f'<p class="byline"><a href="{author}">{text}</a></p>'
                    f'<p class="imprint"><a href="{publisher}">Publisher</a></p>')
        else:
            body = (f'<p class="byline"><a href="{publisher}">Publisher</a></p>'
                    f'<p class="credit"><a href="{author}">{text}</a></p>')
        pages[book_url(i)] = sites.page(sites.title_of(i), f'<div class="entry"><h1>{sites.title_of(i)}</h1>{body}</div>')
    for i in hide or ():
        pages.pop(book_url(i), None)
    return pages


def recipe_dict(rule=None, **extract):
    return {"name": "demo", "site": HOST, "fetcher": "requests", "seeds": {"urls": [BOOKS]},
            "layers": [{"follow": {"type": "url", "url_regex": "/book/"}}],
            "extract": {"per_page": "one", "rule": rule or {"type": "css", "selector": "p.byline a"}, **extract}}


def run(coro):
    return asyncio.run(coro)


def do_relabel(pages, labels, recipe=None, sample=5):
    fetcher = FakeFetcher(pages)
    lines: list[str] = []
    return run(relabel(recipe or recipe_dict(), labels, {"requests": fetcher}, sample=sample, progress=lines.append)), fetcher, lines


def labels_for(*indexes, none=(), current=None):
    """Author link chosen on each of the pages `indexes`; None on the pages in `none`."""
    out = {book_url(i): sites.author_site(i) for i in indexes}
    out.update({book_url(i): None for i in none})
    return out


class PageCandidatesTest(unittest.TestCase):
    def test_gives_the_outside_non_chrome_links_one_per_url(self):
        pages = book_site()
        info = parse_page(Page(url=book_url(0), final_url=book_url(0), status=200, html=pages[book_url(0)]), "award.test")
        urls = [l.url for l in page_candidates(info, frozenset())]
        self.assertEqual(urls[:2], [sites.author_site(0), sites.publisher_site(0)])
        self.assertEqual(len(urls), len(set(urls)))
        chrome = {l.key for l in info.links if l.url == sites.publisher_site(0)}
        self.assertNotIn(sites.publisher_site(0), [l.url for l in page_candidates(info, chrome)])


class RelabelOneTest(unittest.TestCase):
    def test_the_starting_rule_is_wrong_on_the_late_books(self):
        result = run(run_recipe(load_recipe(recipe_dict()), FakeFetcher(book_site()), sample=5, progress=lambda l: None))
        got = {a for a, _ in result.rows}
        self.assertIn(sites.publisher_site(4), got)       # the premise of the tests below
        self.assertIn(sites.author_site(0), got)

    def test_a_correction_fixes_a_wrong_pick_and_still_matches_the_unchanged_rows(self):
        labels = labels_for(0, 1, 2, 3, 4, 5)             # 4 and 5 are the corrections, 0 to 3 are unchanged
        rel, _, lines = do_relabel(book_site(), labels)
        self.assertIsNotNone(rel.recipe, rel.reason)
        self.assertTrue(rel.ready)
        self.assertEqual(rel.rule, f"link text '{SHARED.lower()}'")
        self.assertEqual({a for a, _ in rel.sample.rows}, {sites.author_site(i) for i in range(5)})
        self.assertEqual(rel.recipe["extract"]["rule"], {"type": "link_text", "text": SHARED.lower()})
        self.assertNotIn("discovery", rel.recipe)
        self.assertEqual((rel.positives, rel.negatives), (6, 0))
        self.assertIn("Loading the pages you labelled ...", lines)
        self.assertIn("Trying the corrected rule on a sample ...", lines)
        self.assertEqual(rel.recipe["layers"], recipe_dict()["layers"])     # only extract.rule changed

    def test_only_the_extract_rule_is_replaced_and_skip_publishers_stays(self):
        base = recipe_dict(skip_publishers={"authors": "h1"})
        rel, _, _ = do_relabel(book_site(), labels_for(0, 1, 2, 3, 4, 5), base)
        self.assertEqual(rel.recipe["extract"]["skip_publishers"], {"authors": "h1"})
        self.assertEqual(rel.recipe["extract"]["per_page"], "one")

    def test_no_rule_fits_only_the_corrected_pages_when_the_unchanged_rows_disagree(self):
        # The authors' link texts differ, so no text rule exists; p.credit fits only 4 and 5, p.byline only 0 to 3.
        rel, _, _ = do_relabel(book_site(shared_text=False), labels_for(0, 1, 2, 3, 4, 5))
        self.assertIsNone(rel.recipe)
        self.assertFalse(rel.ready)
        self.assertIn("No rule", rel.reason)
        self.assertEqual(rel.conflicts, [])               # no single page explains it
        only_corrected, _, _ = do_relabel(book_site(shared_text=False), labels_for(4, 5))
        self.assertIsNotNone(only_corrected.recipe)       # which is the rule that must never win here
        self.assertIn("p.credit", only_corrected.recipe["extract"]["rule"]["selector"])

    def test_none_of_these_gives_a_rule_that_takes_nothing_there(self):
        pages = book_site(none_text={2: "Homepage"})
        rel, _, _ = do_relabel(pages, labels_for(0, 1, 3, 4, 5, none=(2,)))
        self.assertTrue(rel.ready, rel.reason)
        self.assertEqual(rel.negatives, 1)
        rows = {p for _, p in rel.sample.rows}
        self.assertNotIn(book_url(2), rows)
        self.assertIn(book_url(2), {b for b in rel.sample.no_match})     # the page was visited and gave nothing

    def test_conflicting_labels_name_the_page_that_does_not_fit(self):
        rel, _, _ = do_relabel(book_site(), labels_for(0, 1, 3, 4, 5, none=(2,)))   # 2's author link has the shared text
        self.assertIsNone(rel.recipe)
        self.assertEqual([c["page"] for c in rel.conflicts], [book_url(2)])
        self.assertIn("doesn't fit your other choices", rel.conflicts[0]["problem"])
        self.assertEqual(rel.reason, "No rule fits all your choices.")

    def test_two_misfits_name_no_page_and_the_reason_promises_none(self):
        pages = book_site(mixed_from=6)
        result, _, _ = do_relabel(pages, labels_for(0, 1, 2, 3, none=(4, 5)))
        self.assertIsNone(result.recipe)
        self.assertEqual(result.conflicts, [])
        self.assertNotIn("below", result.reason)
        self.assertIn("Undo some of your corrections", result.reason)

    def test_fewer_than_two_positive_pages_stop_with_a_reason(self):
        rel, _, _ = do_relabel(book_site(), labels_for(0, none=(1, 2)))
        self.assertIsNone(rel.recipe)
        self.assertEqual(rel.reason, "Choose the author's website on at least two pages.")
        self.assertEqual(do_relabel(book_site(), {})[0].reason, "Choose the author's website on at least two pages.")

    def test_a_page_that_cannot_be_loaded_is_unchecked_and_the_check_goes_on(self):
        rel, _, _ = do_relabel(book_site(hide=(5,)), labels_for(0, 1, 2, 3, 4, 5))
        self.assertEqual(rel.unchecked, [book_url(5)])
        self.assertTrue(rel.ready)
        few, _, _ = do_relabel(book_site(hide=(1, 2, 3, 4, 5)), labels_for(0, 1, 2, 3, 4, 5))
        self.assertEqual(few.unchecked, [book_url(i) for i in (1, 2, 3, 4, 5)])
        self.assertIsNone(few.recipe)
        self.assertEqual(few.reason, "Choose the author's website on at least two pages.")

    def test_a_chosen_link_that_is_no_longer_on_the_page_stops_the_check(self):
        labels = labels_for(0, 1, 2)
        labels[book_url(3)] = "https://not-on-the-page.test/"
        rel, _, _ = do_relabel(book_site(), labels)
        self.assertIsNone(rel.recipe)
        self.assertEqual([c["page"] for c in rel.conflicts], [book_url(3)])
        self.assertIn("no longer on this page", rel.conflicts[0]["problem"])

    def test_a_positive_link_is_never_chrome(self):
        # Every page links the same author site (a sample-wide link counts as chrome), plus its own publisher.
        shared = "https://shared-author.test/"
        pages = sites.static_pages()
        pages[BOOKS] = sites.page("Books", "<h1>Books</h1>" + sites.cards([sites.NAMES[i] for i in range(5)]))
        for i in range(5):
            pages[book_url(i)] = sites.page(sites.title_of(i), (
                f'<div class="entry"><h1>{sites.title_of(i)}</h1><p class="byline"><a href="{shared}">{SHARED}</a></p>'
                f'<p class="imprint"><a href="{sites.publisher_site(i)}">Publisher</a></p></div>'))
        labels = {book_url(i): shared for i in range(5)}
        info = [parse_page(Page(url=u, final_url=u, status=200, html=pages[u]), "award.test") for u in labels]
        self.assertIn(dsc.page_key(shared), dsc.sample_chrome(info))          # the premise
        rel, _, _ = do_relabel(pages, labels)
        self.assertTrue(rel.ready, rel.reason)
        self.assertEqual({a for a, _ in rel.sample.rows}, {shared})

    def test_a_weak_rule_says_so(self):
        # One outside link per page after the chrome is gone, and nothing telling about it: the last resort.
        pages = sites.static_pages()
        pages[BOOKS] = sites.page("Books", "<h1>Books</h1>" + sites.cards([sites.NAMES[i] for i in range(5)]))
        for i in range(5):
            pages[book_url(i)] = sites.page(sites.title_of(i), (
                f'<div class="entry"><h1>{sites.title_of(i)}</h1><p class="{"abcde"[i] * 3}"><a href="{sites.author_site(i)}">{sites.NAMES[i]} {i}</a></p></div>'))
        rel, _, _ = do_relabel(pages, labels_for(0, 1, 2, 3, 4))
        self.assertTrue(rel.ready, rel.reason)
        self.assertEqual(rel.confidence, "low")
        self.assertEqual(rel.recipe["extract"]["rule"]["type"], "url")

    def test_a_link_the_publisher_filter_drops_is_a_warning_and_the_result_stays_ready(self):
        pages = sites.static_pages()
        pages[BOOKS] = sites.page("Books", "<h1>Books</h1>" + sites.cards([sites.NAMES[i] for i in range(5)]))
        links = [sites.author_site(0), "https://bigpublisher.test/sam", "https://bigpublisher.test/ann",
                 sites.author_site(3), sites.author_site(4)]
        for i, link in enumerate(links):
            pages[book_url(i)] = sites.page(sites.title_of(i), (
                f'<div class="entry"><h1>{sites.title_of(i)}</h1><a class="by" href="/x">{sites.NAMES[i]}</a>'
                f'<a href="{link}">website</a></div>'))
        base = recipe_dict(skip_publishers={"authors": "a.by"}, rule={"type": "link_text", "text": "website"})
        labels = {book_url(i): link for i, link in enumerate(links)}
        rel, _, _ = do_relabel(pages, labels, base)
        self.assertTrue(rel.ready, rel.reason)
        self.assertEqual(rel.conflicts, [])
        self.assertEqual(len(rel.warnings), 2)
        self.assertIn(f"The publisher filter leaves out the link you chose on {book_url(1)}; that author won't be collected.",
                      rel.warnings)

    def test_never_a_first_external_rule_or_a_url_made_up(self):
        for pages in (book_site(), book_site(shared_text=False, mixed_from=6)):
            rel, _, _ = do_relabel(pages, labels_for(0, 1, 2, 3, 4))
            self.assertIsNotNone(rel.recipe)
            self.assertNotEqual(rel.recipe["extract"]["rule"]["type"], "first_external")


class SamplePagesTest(unittest.TestCase):
    """The page's own pick is always among its links, so an unchanged row can be sent back as a label."""

    def sample(self, pages, rule=None, urls=None):
        fetcher = FakeFetcher(pages)
        cache = dsc.CachingFetcher(fetcher, dsc.FetchBudget(100))
        recipe = recipe_dict(rule or {"type": "link_text", "text": "visit the author"})
        result = run(run_recipe(load_recipe(recipe), cache, sample=5, progress=lambda l: None))
        return result, run(dsc.sample_pages(recipe, result, cache, "award.test")), fetcher

    def test_an_author_on_every_sampled_page_is_still_offered_as_the_current_link(self):
        shared = "https://series-author.test/"
        pages = sites.static_pages()
        pages[BOOKS] = sites.page("Books", "<h1>Books</h1>" + sites.cards([sites.NAMES[i] for i in range(5)]))
        for i in range(5):
            pages[book_url(i)] = sites.page(sites.title_of(i), (
                f'<div class="entry"><h1>{sites.title_of(i)}</h1><p class="byline"><a href="{shared}">{SHARED}</a></p>'
                f'<p class="imprint"><a href="{sites.publisher_site(i)}">Publisher</a></p></div>'))
        result, got, _ = self.sample(pages)
        infos = [parse_page(Page(url=u, final_url=u, status=200, html=pages[u]), "award.test") for u in (book_url(i) for i in range(5))]
        self.assertIn(dsc.page_key(shared), dsc.sample_chrome(infos))        # the premise: chrome by the sample-wide rule
        self.assertEqual(len(got), 5)
        for entry in got:
            self.assertEqual(entry["current"], shared)
            self.assertEqual(entry["links"][0]["url"], shared)               # put first, built from the page's own link
            self.assertEqual(entry["links"][0]["text"], SHARED)
            self.assertIn(sites.publisher_site(next(i for i in range(5) if book_url(i) == entry["page"])), [l["url"] for l in entry["links"]])

    def test_a_current_link_past_the_cap_is_put_first_and_the_list_stays_capped(self):
        author = "https://last-link-author.test/"
        pages = sites.static_pages()
        pages[BOOKS] = sites.page("Books", "<h1>Books</h1>" + sites.cards([sites.NAMES[i] for i in range(3)]))
        for i in range(3):
            others = "".join(f'<li><a href="https://filler-{i}-{n}.test/">Filler {n}</a></li>' for n in range(24))
            pages[book_url(i)] = sites.page(sites.title_of(i), (
                f'<div class="entry"><h1>{sites.title_of(i)}</h1><ul>{others}</ul>'
                f'<p class="byline"><a href="{author}x{i}">{SHARED}</a></p></div>'))
        result, got, _ = self.sample(pages)
        self.assertEqual(len(got), 3)
        for entry in got:
            self.assertEqual(len(entry["links"]), dsc.ASK_MAX_LINKS)
            self.assertEqual(entry["links"][0]["url"], entry["current"])
            self.assertTrue(entry["current"].startswith(author))
            self.assertEqual(len({l["url"] for l in entry["links"]}), dsc.ASK_MAX_LINKS)

    def test_a_current_link_already_offered_stays_where_it_is(self):
        result, got, _ = self.sample(book_site())
        for entry in got:
            self.assertEqual([l["url"] for l in entry["links"]].count(entry["current"]), 1)
        self.assertEqual(got[0]["links"][0]["url"], got[0]["current"])      # the author link comes first on this page anyway


class JudgeManyTest(unittest.TestCase):
    def result(self, rows):
        return RunResult(rows=list(rows), pairs=list(rows))

    def test_a_rejected_link_that_is_still_taken_is_a_conflict(self):
        page = f"{HOST}/winners/"
        labels = {page: {"https://a.test/": True, "https://b.test/": False}}
        conflicts = dsc.judge_many(labels, self.result([("https://a.test/", page), ("https://b.test/", page)]))
        self.assertEqual([c["problem"] for c in conflicts], ["A link you rejected is still taken: https://b.test/"])
        self.assertEqual(conflicts[0]["page"], page)

    def test_a_kept_link_missing_from_a_visited_page_is_a_conflict(self):
        page = f"{HOST}/winners/"
        labels = {page: {"https://a.test/": True, "https://c.test/": True, "https://b.test/": False}}
        conflicts = dsc.judge_many(labels, self.result([("https://a.test/", page)]))
        self.assertEqual([c["problem"] for c in conflicts], ["A link you kept was not taken: https://c.test/"])

    def test_agreeing_samples_and_unvisited_pages_are_fine(self):
        page, other = f"{HOST}/winners/", f"{HOST}/more/"
        labels = {page: {"https://a.test/": True, "https://b.test/": False}, other: {"https://z.test/": True}}
        self.assertEqual(dsc.judge_many(labels, self.result([("https://a.test/", page)])), [])
        self.assertEqual(dsc.judge_many(labels, self.result([])), [])


class JudgeSampleTest(unittest.TestCase):
    """The derivation rules these out; they mean a page changed between the check and the sample."""

    def result(self, rows=(), no_match=(), publishers=()):
        return RunResult(rows=list(rows), pairs=list(rows), no_match=list(no_match), publishers=list(publishers))

    def test_a_positive_page_without_its_row_is_a_blocking_conflict(self):
        page, author = book_url(0), sites.author_site(0)
        conflicts, warnings = judge_sample({page: author}, self.result(rows=[(sites.publisher_site(0), page)]))
        self.assertEqual([c["page"] for c in conflicts], [page])
        self.assertEqual(warnings, [])
        conflicts, _ = judge_sample({page: author}, self.result(no_match=[page]))
        self.assertEqual(len(conflicts), 1)

    def test_a_none_page_with_a_row_is_a_blocking_conflict(self):
        page = book_url(0)
        conflicts, _ = judge_sample({page: None}, self.result(rows=[(sites.author_site(0), page)]))
        self.assertEqual([c["page"] for c in conflicts], [page])

    def test_pages_the_sample_did_not_visit_and_agreeing_rows_are_fine(self):
        a, b = book_url(0), book_url(1)
        self.assertEqual(judge_sample({a: sites.author_site(0), b: sites.author_site(1)},
                                      self.result(rows=[(sites.author_site(0), a)])), ([], []))
        self.assertEqual(judge_sample({a: None}, self.result(no_match=[a])), ([], []))

    def test_a_publisher_filtered_link_is_only_a_warning(self):
        page, author = book_url(0), "https://bigpublisher.test/sam"
        conflicts, warnings = judge_sample({page: author}, self.result(publishers=[(author, page, "same site serves several authors")]))
        self.assertEqual(conflicts, [])
        self.assertEqual(len(warnings), 1)


def listing_site(rejected_same_shape=False):
    """One winners page: eight authors in div.authors, plus one link that is not an author's website."""
    links = "".join(f'<li><a href="{sites.author_site(i)}">{sites.NAMES[i]}</a></li>' for i in range(8))
    other = ('<li><a href="https://not-an-author.test/">Sponsor shout-out</a></li>' if rejected_same_shape
             else '<li><a class="sponsor" href="https://not-an-author.test/">Sponsor shout-out</a></li>')
    pages = sites.static_pages()
    pages[f"{HOST}/winners/"] = sites.page("Winners", f'<h1>Winners</h1><ul class="authors">{links}{other}</ul>')
    return pages


def many_recipe(rule=None):
    return {"name": "demo", "site": HOST, "fetcher": "requests", "seeds": {"urls": [f"{HOST}/winners/"]},
            "extract": {"per_page": "many", "rule": rule or {"type": "url"}}}


class RelabelManyTest(unittest.TestCase):
    def labels(self, rejected=("https://not-an-author.test/",)):
        page = f"{HOST}/winners/"
        marks = {sites.author_site(i): True for i in range(8)}
        marks.update({u: False for u in rejected})
        return {page: marks}

    def test_a_rejected_row_is_gone_and_every_kept_row_stays(self):
        for same_shape in (False, True):
            with self.subTest(same_shape=same_shape):
                rel, _, _ = do_relabel(listing_site(same_shape), self.labels(), many_recipe(), sample=5)
                self.assertTrue(rel.ready, rel.reason)
                got = {a for a, _ in rel.sample.rows}
                self.assertEqual(got, {sites.author_site(i) for i in range(8)})
                self.assertNotIn("https://not-an-author.test/", got)
                self.assertEqual(rel.recipe["extract"]["per_page"], "many")
                self.assertNotEqual(rel.recipe["extract"]["rule"]["type"], "first_external")
                self.assertEqual((rel.positives, rel.negatives), (8, 1))

    def test_nothing_to_reject_or_contradicting_marks_stop_with_a_reason(self):
        page = f"{HOST}/winners/"
        rel, _, _ = do_relabel(listing_site(), {page: {sites.author_site(i): True for i in range(8)}}, many_recipe())
        self.assertIsNone(rel.recipe)
        self.assertIn("at least one", rel.reason)
        # the same link kept and rejected: no rule can do both
        marks = {sites.author_site(i): True for i in range(8)}
        both = {page: marks, f"{HOST}/other/": {sites.author_site(0): False}}
        pages = listing_site()
        pages[f"{HOST}/other/"] = pages[page]
        rel, _, _ = do_relabel(pages, both, many_recipe())
        self.assertIsNone(rel.recipe)
        self.assertTrue(rel.reason)

    def test_derive_many_without_keep_and_reject_is_unchanged(self):
        pages = listing_site()
        info = parse_page(Page(url=f"{HOST}/winners/", final_url=f"{HOST}/winners/", status=200, html=pages[f"{HOST}/winners/"]), "award.test")
        group = dsc.best_outside_group(info, frozenset(), 5)
        keys = {l.key for l in group.links}
        plain = dsc.derive_many([(info, keys)], group, [], "award.test")
        same = dsc.derive_many([(info, keys)], group, [], "award.test", keep=None, reject=set())
        self.assertEqual(plain, same)
        self.assertIsNotNone(plain)


if __name__ == "__main__":
    unittest.main()
