import unittest

from author_crawler.scrapers.publishers import (
    SHARED_SITE, SHOP_PAGE, author_names, is_shop_page, name_in_host, name_tokens, split_publisher_links,
)


class TestNames(unittest.TestCase):
    def test_author_names_reads_every_match(self):
        html = '<a href="/author/search?author=1"> Jane\n <b>Doe</b> </a><a href="/author/search?author=2"></a>' \
               '<a href="/author/search?author=3">Sam Roe</a><a href="/other">No</a>'
        self.assertEqual(author_names(html, "a[href*='author/search']"), ["Jane Doe", "Sam Roe"])

    def test_tokens_are_ascii_lowercase_without_credentials(self):
        self.assertEqual(name_tokens("Dr. Zoë O'Brien, Ph.D., MA"), ("zoe", "obrien"))
        self.assertEqual(name_tokens("J.K. Roe MD"), ("j", "k", "roe"))
        self.assertEqual(name_tokens("Jack Ma"), ("jack", "ma"))  # a surname, not a degree

    def test_name_in_host(self):
        for url, name in (
            ("https://www.janedoe.test/", "Jane Doe"),       # first+last
            ("https://books-by-obrien.test/", "Pat O’Brien"),  # one long token
            ("https://zoe-lin.test/", "Zoë Q. Lin"),    # accents, initial skipped
            ("https://samroe.example.test/", "Sam T. Roe, PhD"),
        ):
            with self.subTest(url=url):
                self.assertTrue(name_in_host(url, [name]))

    def test_name_not_in_host(self):
        for url, name in (
            ("https://bigpublisher.test/janedoe", "Jane Doe"),     # path does not count
            ("https://littlebookspress.test/", "Little Books"),    # generic words
            ("https://phdpress.test/", "Sam Roe, PhD"),            # credentials
            ("https://roe.test/", "Sam Roe"),                      # token too short
            ("https://example.jane/", "Jane Doe"),                 # suffix label
            ("https://anything.test/", ""),
        ):
            with self.subTest(url=url, name=name):
                self.assertFalse(name_in_host(url, [name]))

    def test_shop_paths_are_whole_segments(self):
        for path in ("/product/1", "/Shop", "/p/abc", "/a/BookDetails/2", "/listing/9/"):
            self.assertTrue(is_shop_page("https://x.test" + path), path)
        for path in ("/", "/workshop", "/shopping-tips", "/press", "/?page=shop"):
            self.assertFalse(is_shop_page("https://x.test" + path), path)


class TestSplit(unittest.TestCase):
    def split(self, *books):
        rows = [(link, f"page{i}") for i, (_, link) in enumerate(books)]
        names = {f"page{i}": authors for i, (authors, _) in enumerate(books)}
        kept, dropped = split_publisher_links(rows, names)
        return [link for link, _ in kept], [(link, reason) for link, _, reason in dropped]

    def test_name_in_host_wins_over_the_other_rules(self):
        kept, dropped = self.split(
            (["Jane Doe"], "https://janedoe.test/shop"),
            (["Sam Roe"], "https://janedoe.test/about"),
        )
        self.assertEqual(kept, ["https://janedoe.test/shop"])
        self.assertEqual(dropped, [("https://janedoe.test/about", SHARED_SITE)])

    def test_host_shared_by_different_authors(self):
        kept, dropped = self.split(
            (["Sam Roe"], "https://www.pub.test/a"),
            (["Sam Roe", "Ann Poe"], "https://pub.test/b"),
        )
        self.assertEqual(kept, [])
        self.assertEqual([reason for _, reason in dropped], [SHARED_SITE, SHARED_SITE])

    def test_one_author_with_several_books_is_kept(self):
        kept, dropped = self.split(
            (["Sam Roe, PhD"], "https://indie.test/"),
            (["SAM ROE"], "https://indie.test/"),
            ([], "https://indie.test/"),  # no name: not a different set
        )
        self.assertEqual((len(kept), dropped), (3, []))

    def test_pages_without_names_still_get_the_shop_rule_and_the_shared_host(self):
        kept, dropped = self.split(
            (["Sam Roe"], "https://pub.test/a"), (["Ann Poe"], "https://pub.test/b"),
            ([], "https://pub.test/c"), ([], "https://other.test/product/1"), ([], "https://other.test/"),
        )
        self.assertEqual(kept, ["https://other.test/"])
        self.assertEqual(dropped[-2:], [("https://pub.test/c", SHARED_SITE),
                                        ("https://other.test/product/1", SHOP_PAGE)])


if __name__ == "__main__":
    unittest.main()
