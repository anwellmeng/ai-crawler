"""Adding an award in real browsers against the real service, a real Postgres and the real discovery
container over the desktop's made-up award sites. Skipped like test_page.py."""

import re

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
from playwright.sync_api import expect  # noqa: E402

from tests import sites  # noqa: E402
from tests.unit.test_web_adding import AddingBase, picks  # noqa: E402
from tests.web.test_awards_page import AwardPage  # noqa: E402

CODE = "<img src=x onerror=alert(1)>"
QUESTION = "Which link belongs to each author?"


class AddPage(AwardPage, AddingBase):
    def setUp(self):
        super().setUp()
        self.site = sites.byline_site()

    def sample_waits(self):
        """Read and answered before the page looks: a sample waits."""
        view, _ = self.to_result()
        return view

    def library(self, page):
        page.get_by_role("navigation").get_by_role("link", name="Award library").click()

    def fill(self, page, name="Harbor Book Prize"):
        page.get_by_label("Award name").fill(name)
        page.get_by_label("Winners page").fill(self.site.start)

    def pick(self, page, n, link):
        """The answer to question n: a link's address, or None for "None of these"."""
        page.get_by_role("group").nth(n).get_by_role("radio", name=link or "None of these").check()

    def right(self, view):
        """The right links, in the order asked."""
        question = view["question"]
        chosen = picks(self.site, question)["picks"]
        return [p["links"][chosen[p["page"]]]["url"] for p in question["pages"]]


class TestAdding(AddPage):
    def test_from_an_address_to_everyones_library(self):
        page = self.visit(self.ann, "#/awards")
        page.get_by_role("button", name="Add award").click()
        expect(page.get_by_role("heading", name="Add an award", level=1)).to_be_visible()
        page.get_by_role("button", name="Check award page").click()
        expect(page.get_by_text("Give the award a name.")).to_be_visible()
        self.fill(page)
        page.get_by_role("button", name="Check award page").dblclick()
        strip = page.get_by_label("Your searches and collections")
        expect(strip.get_by_text("Starting…")).to_be_visible()
        expect(page.locator("main").get_by_text("You can close this page or your computer. It carries on.")).to_be_visible()
        expect(strip.get_by_role("link", name="View progress")).to_have_count(0)      # this is that page
        self.assertEqual((len(self.containers.launched), len(self.rows(self.ann, "SELECT 1 FROM app.discoveries"))), (1, 1))
        page.get_by_role("link", name="Settings").click()
        expect(strip.get_by_role("link", name="View progress")).to_be_visible()
        self.play()
        expect(strip.get_by_text("Your answer is needed")).to_be_visible()
        expect(page.get_by_role("heading", name="Settings", level=1)).to_be_visible()      # nobody was moved
        strip.get_by_role("link", name="Answer questions").click()
        expect(page.get_by_role("heading", name=QUESTION)).to_be_visible()
        right = self.right(self.see(self.page.get("/api/discoveries").json()["discoveries"][0]["id"]))
        count = len(right)
        self.assertGreaterEqual(count, 5)
        expect(page.get_by_text(f"0 of {count} answered")).to_be_visible()
        for n in range(count - 2):
            self.pick(page, n, right[n])
        page.get_by_role("button", name="Use these answers").click()
        expect(page.get_by_text("2 questions still need an answer")).to_be_visible()
        expect(page.get_by_text("Choose one answer for this page")).to_have_count(2)
        expect(page.get_by_role("group").nth(count - 2).get_by_role("radio").first).to_be_focused()
        self.assertEqual(len(self.containers.launched), 1)      # nothing was sent
        page.get_by_role("link", name="Results").click()
        self.library(page)
        expect(page.get_by_text(f"{count - 2} of {count} answered")).to_be_visible()      # and nothing was lost
        for n in (count - 2, count - 1):
            self.pick(page, n, right[n])
        expect(page.get_by_text(f"{count} of {count} answered")).to_be_visible()
        page.get_by_role("button", name="Use these answers").dblclick()
        expect(page.locator("main").get_by_text("No Claude charge. Nothing is shared until you approve it.")).to_be_visible()
        read = sum(self.fetched.values())
        self.play()
        expect(page.get_by_role("heading", name="Check the sample")).to_be_visible()
        self.assertEqual(len(self.containers.launched), 2)
        self.assertEqual([k for k, n in self.fetched.items() if n > 1], [], read)
        for website in right[:3]:
            expect(page.locator("main").get_by_text(f"→ {website}")).to_be_visible()
        expect(page.get_by_text("How the pages are read")).to_have_count(0)
        other = self.visit(self.ben, "#/awards")
        expect(other.get_by_text("Mom's Choice Awards").first).to_be_visible()
        expect(other.get_by_text("Harbor Book Prize")).to_have_count(0)
        page.get_by_role("button", name="Approve and save").click()
        expect(page.get_by_text("Harbor Book Prize was added. Everyone can collect it now.")).to_be_visible()
        expect(page.get_by_role("heading", name="Award library", level=1)).to_be_visible()
        expect(page.get_by_text("Awards you’re adding")).to_have_count(0)
        expect(strip.get_by_text("Harbor Book Prize")).to_have_count(0)
        other.reload()
        row = other.get_by_role("listitem").filter(has_text="Harbor Book Prize")
        expect(row.get_by_role("button", name=re.compile("Collect"))).to_be_visible()
        self.assertEqual(self.problems(), [])

    def test_a_correction_must_be_checked_before_saving(self):
        self.site = sites.one_layer_site()
        view, gone = self.sample_waits(), sites.author_site(3)
        page = self.visit(self.ann, f"#/add/{view['id']}")
        save = page.get_by_role("button", name="Approve and save")
        expect(save).to_be_enabled()
        page.get_by_role("button", name="Check my corrections").click()
        expect(page.get_by_text("Change at least one choice first")).to_be_visible()
        page.get_by_role("button", name=re.compile("^Correct")).first.click()
        page.get_by_role("checkbox", name=gone).uncheck()
        expect(page.get_by_text("Not checked yet")).to_be_visible()
        expect(save).to_be_disabled()
        page.get_by_role("link", name="Settings").click()
        self.library(page)
        expect(page.get_by_role("checkbox", name=gone)).not_to_be_checked()
        page.get_by_role("button", name="Check my corrections").click()
        expect(page.locator("main").get_by_text("You can close this page")).to_be_visible()
        self.play()
        expect(page.get_by_text("After your corrections: 1 removed.")).to_be_visible()
        expect(page.locator("main").get_by_text(f"→ {gone}")).to_have_count(0)
        expect(save).to_be_enabled()
        self.assertEqual(self.problems(), [])

    def test_a_correction_nothing_fits_keeps_the_sample(self):
        view = self.sample_waits()
        entry = view["result"]["pages"][0]
        publisher = next(l["url"] for l in entry["links"] if l["url"] != entry["current"])
        page = self.visit(self.ann, f"#/add/{view['id']}")
        page.get_by_role("button", name=f"Correct {entry['title']}").click()
        page.get_by_role("radio", name=publisher).check()
        page.get_by_role("button", name="Check my corrections").click()
        expect(page.locator("main").get_by_text("You can close this page")).to_be_visible()
        self.play()
        expect(page.get_by_text("The sample below is the one from before.")).to_be_visible()
        expect(page.get_by_text(f"Your choice: {publisher}")).to_be_visible()
        expect(page.get_by_role("button", name="Approve and save")).to_be_disabled()
        page.get_by_role("button", name="Undo my corrections").click()
        expect(page.get_by_text(f"→ {entry['current']}")).to_be_visible()
        expect(page.get_by_role("button", name="Approve and save")).to_be_enabled()

    def test_answered_in_another_tab(self):
        view = self.to_question()
        right = self.right(view)
        one = self.visit(self.ann, f"#/add/{view['id']}")
        two = self.tab(one.context, f"#/add/{view['id']}")
        for page in (one, two):
            for n, link in enumerate(right):
                self.pick(page, n, link)
        one.get_by_role("button", name="Use these answers").click()
        expect(one.locator("main").get_by_text("You can close this page")).to_be_visible()
        two.get_by_role("button", name="Use these answers").click()
        expect(two.get_by_text("That question is no longer open. Nothing was sent.")).to_be_visible()
        expect(two.locator("main").get_by_text("You can close this page")).to_be_visible()
        self.assertEqual(len(self.containers.launched), 2)
        self.play()
        for page in (one, two):
            expect(page.get_by_role("heading", name="Check the sample")).to_be_visible()

    def test_discarding(self):
        view = self.to_question()
        page = self.visit(self.ann, "#/awards")
        page.get_by_role("link", name="Open Harbor Book Prize").click()
        page.get_by_role("button", name="Discard").click()
        page.get_by_role("button", name="Cancel").click()
        self.assertEqual(self.see(view["id"])["state"], "question")
        page.get_by_role("button", name="Discard").click()
        page.get_by_role("button", name="Yes, discard").click()
        expect(page.get_by_text("Harbor Book Prize was discarded.")).to_be_visible()
        expect(page.get_by_role("link", name="Open Harbor Book Prize")).to_have_count(0)
        self.assertEqual(self.rows(self.ann, "SELECT 1 FROM app.discovery_pages"), [])
        page.goto(f"{self.address}/#/add/{view['id']}")
        expect(page.get_by_text(re.compile("This isn’t here any more"))).to_be_visible()

    def test_stopping_and_going_on(self):
        page = self.visit(self.ann, "#/add")
        self.fill(page)
        page.get_by_role("button", name="Check award page").click()
        expect(page.locator("main").get_by_text("You can close this page")).to_be_visible()
        page.locator("main").get_by_role("button", name="Stop").click()
        expect(page.get_by_role("heading", name="Stopped")).to_be_visible()
        self.ran = len(self.containers.launched)
        page.get_by_role("button", name="Try again").click()
        expect(page.locator("main").get_by_text("You can close this page")).to_be_visible()
        self.play()
        expect(page.get_by_role("heading", name=QUESTION)).to_be_visible()

    def test_a_site_that_refuses_says_what_to_do(self):
        self.site = sites.Site({"https://wall.test/w": "<title>Robot Challenge Screen</title><p>Checking the site connection security</p>"}, "https://wall.test/w")
        page = self.visit(self.ann, "#/add")
        self.fill(page)
        page.get_by_role("button", name="Check award page").click()
        self.play()
        expect(page.locator("main").get_by_text(re.compile("refused our server.*desktop app"))).to_be_visible()
        page.get_by_role("link", name="Back to the Award library").click()
        expect(page.get_by_role("listitem").filter(has_text="Harbor Book Prize").get_by_text("Couldn’t")).to_be_visible()

    def test_what_a_site_says_is_only_text(self):
        coded = CODE.replace("<", "&lt;").replace(">", "&gt;")
        self.site.pages.update({url: re.sub(r"<h1>", f"<h1>{coded} ", html).replace("<title>", f"<title>{coded} ").replace("Jane Doe", coded)
                                for url, html in self.site.pages.items() if "/book/" in url})
        view = self.new(f"Harbor {CODE}").json()
        self.play()
        page = self.visit(self.ann, f"#/add/{view['id']}")
        expect(page.get_by_role("heading", name=QUESTION)).to_be_visible()
        for step in ("question", "result"):
            with self.subTest(step):
                self.assertGreater(page.locator("main").get_by_text(CODE).count(), 0)
                self.assertEqual(page.locator("main img").count(), 0)
                self.assertEqual([h for h in page.locator("a").evaluate_all("all => all.map(a => a.getAttribute('href'))") if not h.startswith("#/")], [])
            if step == "question":
                self.assertEqual(self.answer(self.see(view["id"])).status_code, 200)
                self.play()
                page.reload()
                expect(page.get_by_role("heading", name="Check the sample")).to_be_visible()
        self.assertEqual(self.trouble, [])

    def test_a_waiting_question_asks_nothing(self):
        view = self.to_question()
        page = self.visit(self.ann, f"#/add/{view['id']}")
        page.get_by_role("heading", name=QUESTION).wait_for()
        page.wait_for_load_state("networkidle")
        asked = []
        page.on("request", lambda r: asked.append(r.url))
        page.wait_for_timeout(11_000)
        self.assertEqual(asked, [])

    def test_the_sizes_and_both_colours(self):
        question, result = self.to_question(), self.sample_waits()
        for scheme in ("light", "dark"):
            page = self.visit(self.ann, color_scheme=scheme)
            for width, height in ((1000, 700), (720, 520), (390, 800)):
                page.set_viewport_size({"width": width, "height": height})
                for hash in ("#/awards", "#/add", f"#/add/{question['id']}", f"#/add/{result['id']}"):
                    with self.subTest(f"{scheme} {width} {hash[:12]}"):
                        page.goto(f"{self.address}/{hash}")
                        page.get_by_role("heading", level=1).wait_for()
                        page.wait_for_load_state("networkidle")
                        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                        footer = page.locator(".box.footer")
                        if footer.count():
                            self.assertLess(footer.bounding_box()["height"], height * 0.45)


class TestAddingSafari(AddPage):
    engine = "webkit"
    test_from_an_address_to_everyones_library = TestAdding.test_from_an_address_to_everyones_library
    test_a_correction_must_be_checked_before_saving = TestAdding.test_a_correction_must_be_checked_before_saving
    test_the_sizes_and_both_colours = TestAdding.test_the_sizes_and_both_colours


class TestAddingFirefox(TestAddingSafari):
    engine = "firefox"
