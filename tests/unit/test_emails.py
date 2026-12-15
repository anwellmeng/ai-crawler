import time
import unittest

from author_crawler import emails


class TestOnPage(unittest.TestCase):
    def assertFound(self, email, *pages):
        for page in pages:
            with self.subTest(page=page):
                self.assertTrue(emails.on_page(email, emails._prepare(page)))

    def assertMissing(self, email, *pages):
        for page in pages:
            with self.subTest(page=page):
                self.assertFalse(emails.on_page(email, emails._prepare(page)))

    def test_plain(self):
        self.assertFound(
            "jane@janedoe.com",
            "Write to jane@janedoe.com.",
            "Write to Jane@JaneDoe.com, please",
            "[email](mailto:jane@janedoe.com)",
            "(jane@janedoe.com)",
            "_jane@janedoe.com_",
            "**jane@janedoe.com**",
            "jane@janedoe.com. Thanks!",
            "<jane@janedoe.com>",
        )

    def test_written_out_to_dodge_spam_bots(self):
        self.assertFound(
            "jane@janedoe.com",
            "jane [at] janedoe [dot] com",
            "jane (at) janedoe (dot) com",
            "jane{at}janedoe{dot}com",
            "jane <at> janedoe <dot> com",
            "jane[@]janedoe[.]com",
            "jane(@)janedoe(.)com",
            "jane @ janedoe . com",
            "jane at janedoe dot com",
            "jane AT janedoe DOT com",
            "janeATjanedoeDOTcom",
            "jane -at- janedoe -dot- com",
            "jane *at* janedoe *dot* com",
            "jane _at_ janedoe _dot_ com",
            "jane (at sign) janedoe (dot) com",
            "jane [ AT ] janedoe [ DOT ] com",
            "jane [at] janedoe.com",
            "jane@janedoe dot com",
            "jane@janedoe(dot)com",
            "jane&#64;janedoe&#46;com",
            "mailto:jane%40janedoe.com",
            "jane＠janedoe.com",
            "jane@​janedoe.com",
            "jane\\[at\\]janedoe\\[dot\\]com",
        )

    def test_dots_and_dashes_in_the_name(self):
        self.assertFound("jane.doe@jane-doe.co.uk",
                         "jane.doe@jane-doe.co.uk",
                         "jane dot doe at jane-doe dot co dot uk",
                         "jane [dot] doe [at] jane [dash] doe [dot] co [dot] uk")
        self.assertFound("jane_doe@site.com", r"jane\_doe@site.com", "jane [underscore] doe@site.com")

    def test_miscopied_address_is_not_found(self):
        page = "Contact: JaneDoeWriter@gmail.com"
        self.assertFound("janedoewriter@gmail.com", page)
        self.assertMissing("jandoewriter@gmail.com", page)
        self.assertMissing("janedowriter@gmail.com", page)
        self.assertMissing("janedoewriter@gmail.co", page)

    def test_part_of_a_longer_address_is_not_found(self):
        self.assertMissing("doe@site.com", "jane.doe@site.com", "jane_doe@site.com",
                           "jane-doe@site.com", "janedoe@site.com", "jane+doe@site.com")
        self.assertMissing("jane@site.co", "jane@site.co.uk", "jane@site.com",
                           "jane at site dot co dot uk", "jane [at] site [dot] co [dot] uk")

    def test_the_word_at_in_a_sentence_is_not_an_address(self):
        self.assertMissing("me@janedoe.com", "Visit me at janedoe.com for news.")
        self.assertMissing("books@janedoe.com", "Find my books at janedoe.com")

    def test_bare_at_is_trusted_for_mail_providers(self):
        self.assertFound("janedoebooks@gmail.com", "JaneDoeBooks at gmail.com",
                         "JaneDoeBooks at gmail dot com", "janedoebooks @ gmail.com (delete spaces)")

    def test_large_page_is_fast(self):
        pages = ["word at word dot " * 15_000, "a" * 250_000, "jane " * 50_000,
                 "jane" + " " * 250_000, "jane" + "_" * 250_000, "jane" + "[" * 250_000]
        start = time.perf_counter()
        for page in pages:
            emails.on_page("jane.doe@jane-doe.com", emails._prepare(page))
            emails.on_page("jane@janedoe.com", emails._prepare(page))
        self.assertLess(time.perf_counter() - start, 5)


class TestSortEmails(unittest.TestCase):
    PAGE = "a@one.com b@two.com c@three.com d@four.com e@five.com"

    def test_sorts_by_type(self):
        found = [("a@one.com", "author"), ("b@two.com", "agent"), ("c@three.com", "publicist"),
                 ("d@four.com", "booking"), ("e@five.com", "other")]
        self.assertEqual(
            emails.sort_emails(found, self.PAGE),
            (["a@one.com"], ["b@two.com", "c@three.com", "d@four.com"], ["e@five.com"]),
        )

    def test_unverified_address_is_never_safe(self):
        for kind in ("author", "agent", "other"):
            self.assertEqual(emails.sort_emails([("x@one.com", kind)], self.PAGE),
                             ([], [], ["x@one.com"]))

    def test_cleans_and_deduplicates(self):
        found = [(" mailto:A@One.com ", "author"), ("a@one.com", "author")]
        self.assertEqual(emails.sort_emails(found, self.PAGE), (["a@one.com"], [], []))

    def test_conflicting_labels_need_a_person(self):
        for found in ([("a@one.com", "author"), ("a@one.com", "other")],
                      [("a@one.com", "other"), ("a@one.com", "author")]):
            self.assertEqual(emails.sort_emails(found, self.PAGE), ([], [], ["a@one.com"]))

    def test_drops_junk(self):
        junk = ["abc@xyz.com", "you@example.com", "x@mail.example.com", "support@wix.com",
                "filler@godaddy.com", "logo@2x.png", "not an email", "a@b", "a@b@c.com", ""]
        found = [(j, "author") for j in junk]
        self.assertEqual(emails.sort_emails(found, " ".join(junk)), ([], [], []))


class TestLinksOnPage(unittest.TestCase):
    PAGE = "[Contact](https://Site.com/Contact/) [Form](https://forms.com/f?a=1&amp;b=2) <https://site.com/about>"

    def test_keeps_links_that_are_there(self):
        links = ["https://site.com/contact", "https://forms.com/f?a=1&b=2", "https://site.com/about"]
        self.assertEqual(emails.links_on_page(links, self.PAGE), links)

    def test_drops_everything_else(self):
        links = ["https://site.com/con", "https://site.com/contact-me", "mailto:a@b.com",
                 "/contact", "javascript:alert(1)", ""]
        self.assertEqual(emails.links_on_page(links, self.PAGE), [])

    def test_deduplicates(self):
        links = ["https://site.com/contact", "https://site.com/contact/"]
        self.assertEqual(emails.links_on_page(links, self.PAGE), links[:1])


class TestSourcePages(unittest.TestCase):
    PAGE = ("<!-- page: https://a.test/ -->\nHome, jane@a.test\n\n"
            "<!-- page: https://a.test/contact -->\njane@a.test and sam [at] agency [dot] test")

    def test_first_page_each_address_is_on(self):
        self.assertEqual(emails.source_pages(["jane@a.test"], self.PAGE), ["https://a.test/"])
        self.assertEqual(emails.source_pages(["sam@agency.test", "jane@a.test"], self.PAGE),
                         ["https://a.test/contact", "https://a.test/"])

    def test_nothing_to_report(self):
        self.assertEqual(emails.source_pages(["x@y.test"], self.PAGE), [])
        self.assertEqual(emails.source_pages(["jane@a.test"], "jane@a.test"), [])


if __name__ == "__main__":
    unittest.main()
