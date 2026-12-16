import unittest

from author_crawler.scrapers.recipe import Rule
from author_crawler.scrapers.rules import normalise_href, normalise_text, on_site, select_links

PAGE = "https://award.test/winners/jane"
SITE = "award.test"


def pick(html, *rules, page=PAGE, extract=False):
    return select_links(html, page, rules, SITE, extract=extract)


def rule(type, **kw):
    return Rule(type=type, **kw)


class TestNormalise(unittest.TestCase):
    def test_text_casefold_whitespace_quotes_and_edges(self):
        self.assertEqual(normalise_text("  Author’s \n Website: "), "author's website")
        self.assertEqual(normalise_text("Next →"), "next")
        self.assertEqual(normalise_text("« Previous"), "previous")
        self.assertEqual(normalise_text("Visit Site!"), "visit site")

    def test_href_dropped_when_not_a_web_page(self):
        for href in ("", "  ", "#top", "mailto:a@b.test", "tel:+15551234", "javascript:void(0)",
                     "ftp://files.test/x", "http://tel:+15551234", "https://localhost/x", "http://[bad"):
            with self.subTest(href=href):
                self.assertIsNone(normalise_href(href, PAGE))

    def test_href_resolved_and_cleaned(self):
        self.assertEqual(normalise_href("/about", PAGE), "https://award.test/about")
        self.assertEqual(normalise_href("../x?utm_source=a#frag", PAGE), "https://award.test/x")
        self.assertEqual(normalise_href(" HTTPS://Jane-Doe-Books.TEST/ ", PAGE), "https://jane-doe-books.test/")

    def test_on_site_both_directions(self):
        self.assertTrue(on_site("https://award.test/x", "award.test"))
        self.assertTrue(on_site("https://www.award.test/x", "award.test"))
        self.assertTrue(on_site("https://store.award.test/x", "award.test"))
        self.assertTrue(on_site("https://award.test/x", "store.award.test"))
        self.assertFalse(on_site("https://notaward.test/x", "award.test"))
        self.assertFalse(on_site("https://award.test.evil.test/x", "award.test"))


class TestLinkText(unittest.TestCase):
    HTML = ('<a href="https://a.test/">Author&rsquo;s Website:</a><a href="https://b.test/">Buy</a>'
            '<a href="https://c.test/">Visit the Author\'s website now</a>')

    def test_exact_normalises_apostrophe_colon_case(self):
        self.assertEqual(pick(self.HTML, rule("link_text", text="author's website")), ["https://a.test/"])
        self.assertEqual(pick(self.HTML, rule("link_text", text="AUTHOR’S WEBSITE:")), ["https://a.test/"])

    def test_contains(self):
        got = pick(self.HTML, rule("link_text", text="author's website", match="contains"))
        self.assertEqual(got, ["https://a.test/", "https://c.test/"])

    def test_text_across_child_tags(self):
        html = '<a href="https://a.test/"><span>Click</span> <b>to purchase</b></a>'
        self.assertEqual(pick(html, rule("link_text", text="click to purchase")), ["https://a.test/"])

    def test_empty_text_never_matches_contains(self):
        html = '<a href="https://a.test/"></a>'
        self.assertEqual(pick(html, rule("link_text", text=":", match="contains")), [])


class TestLabel(unittest.TestCase):
    def test_paragraph_label_then_anchor(self):
        html = '<p>Author: <a href="https://jane-doe-books.test/">Jane Doe</a></p>'
        self.assertEqual(pick(html, rule("label", label="Author")), ["https://jane-doe-books.test/"])

    def test_strong_label_then_anchor(self):
        html = '<div><strong>Website:</strong> <a href="https://jane-doe-books.test/">here</a></div>'
        self.assertEqual(pick(html, rule("label", label="Website")), ["https://jane-doe-books.test/"])

    def test_label_case_colon_and_whitespace_are_flexible(self):
        for body in ("website <a", "WEBSITE : <a", "Website:\n  <a"):
            with self.subTest(body=body):
                html = f'<p>{body} href="https://x.test/">x</a></p>'
                self.assertEqual(pick(html, rule("label", label="Website")), ["https://x.test/"])

    def test_text_after_the_label_breaks_the_match(self):
        html = '<p>Website: see <a href="https://x.test/">x</a></p>'
        self.assertEqual(pick(html, rule("label", label="Website")), [])

    def test_label_must_start_a_word(self):
        html = '<p>Subwebsite: <a href="https://x.test/">x</a></p>'
        self.assertEqual(pick(html, rule("label", label="Website")), [])

    def test_text_is_read_back_only_to_the_previous_anchor(self):
        html = ('<p>Author: <a href="https://one.test/">One</a> <a href="https://two.test/">Two</a></p>')
        self.assertEqual(pick(html, rule("label", label="Author")), ["https://one.test/"])

    def test_label_in_a_neighbouring_block_counts_by_climbing(self):
        html = '<div><b>Website:</b></div><div><a href="https://x.test/">x</a></div>'
        self.assertEqual(pick(html, rule("label", label="Website")), ["https://x.test/"])

    def test_scope_limits_the_label_search(self):
        html = ('<p>Website: <a href="https://out.test/">o</a></p>'
                '<div class="sku"><strong>Website:</strong> <a href="https://in.test/">i</a></div>')
        self.assertEqual(pick(html, rule("label", label="Website", scope=".sku")), ["https://in.test/"])


class TestLabelFields(unittest.TestCase):
    """The label must be the whole last field before the link."""

    def labelled(self, body, label="Website"):
        return pick(f"<section>{body}</section>", rule("label", label=label))

    def test_br_separates_fields(self):
        html = 'Publisher: Foo<br>Website: <a href="https://jane.test/">x</a>'
        self.assertEqual(self.labelled(f"<p>{html}</p>"), ["https://jane.test/"])
        self.assertEqual(self.labelled(f"<p>{html.replace('<br>', '<br/>')}</p>"), ["https://jane.test/"])

    def test_block_elements_separate_fields(self):
        html = '<div><div>Publisher: Foo</div>Website: <a href="https://jane.test/">x</a></div>'
        self.assertEqual(self.labelled(html), ["https://jane.test/"])

    def test_inline_tags_do_not_separate(self):
        html = '<p><b>Web</b>site: <a href="https://jane.test/">x</a></p>'
        self.assertEqual(self.labelled(html), ["https://jane.test/"])

    def test_separator_characters_split_fields(self):
        for sep in ("|", "\u2022", "\u00b7", ";"):
            with self.subTest(sep=sep):
                html = f'<p>Publisher: Foo {sep} Website: <a href="https://jane.test/">x</a></p>'
                self.assertEqual(self.labelled(html), ["https://jane.test/"])

    def test_longer_label_does_not_match_a_shorter_one(self):
        html = '<p>Publisher website: <a href="https://pub.test/">x</a></p>'
        self.assertEqual(self.labelled(html), [])
        self.assertEqual(self.labelled(html, label="Publisher website"), ["https://pub.test/"])

    def test_co_author_is_not_author(self):
        html = '<p>Co-Author: <a href="https://pub.test/">x</a></p>'
        self.assertEqual(self.labelled(html, label="Author"), [])
        self.assertEqual(self.labelled('<p>Author: <a href="https://j.test/">x</a></p>', label="Author"), ["https://j.test/"])

    def test_label_is_matched_whole_after_normalising(self):
        html = '<p>WEBSITE\u00a0: <a href="https://jane.test/">x</a></p>'
        self.assertEqual(self.labelled(html), ["https://jane.test/"])

    def test_dl_dt_dd(self):
        html = '<dl><dt>Website</dt><dd><a href="https://jane.test/">x</a></dd></dl>'
        self.assertEqual(self.labelled(html), ["https://jane.test/"])

    def test_table_th_td(self):
        html = '<table><tr><th>Website</th><td><a href="https://jane.test/">x</a></td></tr></table>'
        self.assertEqual(self.labelled(html), ["https://jane.test/"])

    def test_anchor_wrapped_in_span(self):
        html = '<div><strong>Website:</strong> <span><a href="https://jane.test/">x</a></span></div>'
        self.assertEqual(self.labelled(html), ["https://jane.test/"])

    def test_label_and_link_in_sibling_paragraphs(self):
        html = '<div><p>Website:</p><p><a href="https://jane.test/">x</a></p></div>'
        self.assertEqual(self.labelled(html), ["https://jane.test/"])

    def test_climb_stops_after_three_levels(self):
        deep = '<div>Website:</div><div><i><i><i><a href="https://jane.test/">x</a></i></i></i></div>'
        self.assertEqual(self.labelled(deep), [])
        near = '<div>Website:</div><div><i><i><a href="https://jane.test/">x</a></i></i></div>'
        self.assertEqual(self.labelled(near), ["https://jane.test/"])

    def test_text_in_a_sibling_with_another_link_is_not_borrowed(self):
        html = ('<div><p>Website: <a href="https://other.test/">o</a></p>'
                '<p><a href="https://jane.test/">x</a></p></div>')
        self.assertEqual(self.labelled(html), ["https://other.test/"])

    def test_second_link_after_label_does_not_match(self):
        html = '<p>Website: <a href="https://a.test/">A</a> <a href="https://b.test/">B</a></p>'
        self.assertEqual(self.labelled(html), ["https://a.test/"])

    def test_climbing_stops_at_a_link_before_any_text(self):
        html = ('<div><p>Website:</p><p><a href="https://a.test/">A</a></p>'
                '<p><a href="https://b.test/">B</a></p></div>')
        self.assertEqual(self.labelled(html), ["https://a.test/"])

    def test_other_text_nearer_than_the_label_wins(self):
        html = '<p>Website: see <a href="https://x.test/">x</a></p>'
        self.assertEqual(self.labelled(html), [])

    def test_comments_are_not_text(self):
        html = '<p>Website: <!-- Publisher --><a href="https://jane.test/">x</a></p>'
        self.assertEqual(self.labelled(html), ["https://jane.test/"])


class TestOtherRules(unittest.TestCase):
    def test_css_selects_anchor_matches_and_anchors_inside(self):
        html = ('<a class="x" href="https://a.test/">a</a><div class="x"><a href="https://b.test/">b</a>'
                '<a href="https://c.test/">c</a></div><a href="https://d.test/">d</a>')
        self.assertEqual(pick(html, rule("css", selector=".x")), ["https://a.test/", "https://b.test/", "https://c.test/"])

    def test_css_match_without_href_is_ignored(self):
        self.assertEqual(pick('<a class="x" name="n">a</a>', rule("css", selector=".x")), [])

    def test_wraps_img(self):
        html = ('<a href="https://a.test/"><img src="a.png"></a><a href="https://b.test/">text</a>'
                '<a href="https://c.test/"><span><img src="c.png"></span></a>')
        self.assertEqual(pick(html, rule("wraps_img")), ["https://a.test/", "https://c.test/"])

    def test_url_with_regex_and_exclude(self):
        html = ('<a href="/book/1">1</a><a href="/book/2/">2</a><a href="/about">3</a>'
                '<a href="/book/9?draft=1">4</a>')
        got = pick(html, rule("url", url_regex=r"/book/\d+", exclude_regex=r"draft"))
        self.assertEqual(got, ["https://award.test/book/1", "https://award.test/book/2/"])

    def test_exclude_urls_compared_by_page_key(self):
        html = '<a href="/about/">a</a><a href="http://www.award.test/about">a</a><a href="/other">o</a>'
        got = pick(html, rule("url", exclude_urls=("https://award.test/about",)))
        self.assertEqual(got, ["https://award.test/other"])

    def test_scope_only_counts_anchors_inside(self):
        html = '<nav><a href="/n">n</a></nav><main><a href="/m">m</a></main>'
        self.assertEqual(pick(html, rule("url", scope="main")), ["https://award.test/m"])

    def test_scope_matching_nothing_selects_nothing(self):
        self.assertEqual(pick('<a href="/x">x</a>', rule("url", scope=".missing")), [])

    def test_union_keeps_document_order_and_dedupes(self):
        html = ('<a href="https://a.test/">Details</a><a href="https://b.test/"><img src="x"></a>'
                '<a href="https://c.test/"><img src="y">Details</a>')
        got = pick(html, rule("link_text", text="details"), rule("wraps_img"))
        self.assertEqual(got, ["https://a.test/", "https://b.test/", "https://c.test/"])

    def test_duplicates_collapse_by_page_key(self):
        html = '<a href="https://a.test/x">1</a><a href="http://www.a.test/x/#top">2</a>'
        self.assertEqual(pick(html, rule("url")), ["https://a.test/x"])

    def test_unusable_hrefs_are_dropped(self):
        html = ('<a href="mailto:a@b.test">m</a><a href="tel:1">t</a><a href="javascript:x()">j</a>'
                '<a href="#c">c</a><a href="http://tel:+1555">h</a><a>nohref</a><a href="/ok">ok</a>')
        self.assertEqual(pick(html, rule("url")), ["https://award.test/ok"])

    def test_empty_html(self):
        self.assertEqual(pick("", rule("url")), [])


class TestExtractFiltering(unittest.TestCase):
    HTML = ('<a href="/about">home</a><a href="https://www.facebook.com/jane">fb</a>'
            '<a href="https://store.award.test/x">store</a><a href="https://award.test/winners/jane#top">me</a>'
            '<a href="https://jane-doe-books.test/">site</a><a href="https://other.test/">other</a>')

    def test_extract_drops_blocked_award_site_and_self(self):
        self.assertEqual(pick(self.HTML, rule("url"), extract=True),
                         ["https://jane-doe-books.test/", "https://other.test/"])

    def test_follow_mode_keeps_them(self):
        self.assertEqual(len(pick(self.HTML, rule("url"))), 6)

    def test_first_external_takes_only_the_first_survivor(self):
        self.assertEqual(pick(self.HTML, rule("first_external"), extract=True), ["https://jane-doe-books.test/"])

    def test_first_external_respects_scope_and_excludes(self):
        html = ('<a href="https://nav.test/">n</a><div class="bio"><a href="https://skip.test/">s</a>'
                '<a href="https://jane-doe-books.test/">j</a></div>')
        got = pick(html, rule("first_external", scope=".bio", exclude_regex="skip"), extract=True)
        self.assertEqual(got, ["https://jane-doe-books.test/"])

    def test_first_external_in_follow_is_an_error(self):
        with self.assertRaises(ValueError):
            pick("<a href='/x'>x</a>", rule("first_external"))


if __name__ == "__main__":
    unittest.main()
