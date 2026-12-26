"""The Award library tab in real browsers against the real service, a real Postgres and the real collect
container over made-up award sites. Skipped like test_page.py."""

import json
import re
import threading
import time

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
from playwright.sync_api import expect  # noqa: E402

from tests.unit.test_web_collect import CollectBase, definition  # noqa: E402
from tests.web.test_page import PageBase  # noqa: E402

FEST = {"Fall 2024": 24, "Spring 2023": 21, "Fall 2023": 35, "Spring 2022": 25, "Fall 2022": 32, "Spring 2021": 1, "Fall 2021": 0, "Spring 2020": 0, "Fall 2020": 0}


def named(award_id, name, counts):
    """An award whose editions are called as `counts` says."""
    d = definition(award_id, tuple(k.lower().replace(" ", "-") for k in counts), name=name)
    for edition, label in zip(d["editions"], counts):
        edition["label"] = label
    return d


class AwardPage(PageBase, CollectBase):
    def play(self, **options):
        """Outside this thread, where Playwright's own loop runs."""
        failed = []
        for _ in range(100):      # the page says "Starting…" before the service has started anything
            if self.ran < len(self.containers.launched):
                break
            time.sleep(0.05)

        def go():
            try:
                CollectBase.play(self, **options)
            except BaseException as exc:
                failed.append(exc)
        thread = threading.Thread(target=go)
        thread.start()
        thread.join(90)
        if failed:
            raise failed[0]

    def owners_example(self):
        """170 websites, 125 of The BookFest and 45 of Page Turner; 5 complete, 2 partial, 3 failed; 44 repeats."""
        fest, first = {}, [f"fest{i}.test" for i in range(24)]
        n = 24
        for label, count in FEST.items():
            key = label.lower().replace(" ", "-")
            if label == "Fall 2024":
                fest[key] = list(first)
                continue
            shared = first[:13] if label == "Spring 2023" else []
            fest[key] = shared + [f"fest{n + i}.test" for i in range(count - len(shared))]
            n += count - len(shared)
        fest["fall-2023"] += fest["fall-2023"][:31]      # the same author on two pages
        fest["spring-2021"].append(404)
        self.add(named("bookfest", "The BookFest", FEST), fest)
        self.add(named("pageturner", "Page Turner Awards", {"2024": 45}), {"2024": [f"turner{i}.test" for i in range(45)] + [404]})

    def tick(self, page, *names):
        for name in names:
            page.get_by_role("checkbox", name=re.compile(re.escape(name))).check()

    def one_award(self, books=None):
        self.add(definition(), books or {"2024": ["a.test", "b.test"], "2025": ["b.test", "c.test"]})

    def problems(self):
        return [t for t in self.trouble if "409" not in t and "422" not in t]


class TestAwards(AwardPage):
    def test_from_two_awards_to_finding_contacts(self):
        self.owners_example()
        page = self.visit(self.ann)
        page.get_by_role("button", name="Open award library").click()
        expect(page.get_by_role("heading", name="Award library", level=1)).to_be_visible()
        self.tick(page, "The BookFest", "Page Turner Awards")
        expect(page.get_by_text("2 selected")).to_be_visible()
        page.get_by_role("button", name=re.compile("^Choose editions")).click()
        expect(page.get_by_text("10 editions selected")).to_be_visible()
        expect(page.get_by_text("No Claude charge").first).to_be_visible()
        page.get_by_role("button", name="Collect 10 editions").dblclick()
        strip = page.get_by_label("Your searches and collections")
        expect(strip.get_by_text("Starting…").first).to_be_visible()
        expect(strip.get_by_text("This usually takes one to two minutes.").first).to_be_visible()
        expect(page.get_by_role("heading", name="Collecting websites")).to_be_visible()
        self.assertEqual(len(self.containers.launched), 1)
        page.get_by_role("link", name="Settings").click()
        self.play()
        expect(strip.get_by_text("170 websites found")).to_be_visible(timeout=20_000)
        expect(strip.get_by_text("5 complete · 2 partial · 3 failed")).to_be_visible()
        expect(page.get_by_role("heading", name="Settings", level=1)).to_be_visible()      # nobody was moved
        strip.get_by_role("link", name="View collection").click()
        expect(page.get_by_role("heading", name="170 websites found")).to_be_visible()
        main = page.locator("main")
        expect(main.get_by_text("125 websites").first).to_be_visible()
        expect(main.get_by_text("32 websites").first).to_be_visible()
        page.get_by_role("button", name="Review websites").click()
        expect(page.get_by_role("heading", name="Review websites", level=1)).to_be_visible()
        expect(main.get_by_text("From 2 awards · 7 editions")).to_be_visible()
        expect(main.get_by_text("170 unique websites")).to_be_visible()
        expect(main.get_by_text(re.compile("^44 repeated links were combined"))).to_be_visible()
        expect(main.get_by_text(re.compile("2 pages couldn.t be read"))).to_be_visible()
        with page.expect_download() as download:
            page.get_by_role("link", name="Save website list").click()
        with open(download.value.path(), encoding="utf-8") as f:
            self.assertEqual(f.readline().strip(), "author_website_url,source_url,source_award")
        self.assertEqual(self.rows(self.ann, "SELECT count(*) AS n FROM app.runs")[0]["n"], 0)      # nothing was started
        for _ in range(2):      # where the tab was left, then its first page
            page.get_by_role("navigation").get_by_role("link", name="Award library").click()
        row = page.get_by_role("listitem").filter(has_text="The BookFest").first
        expect(row.get_by_text("125 websites")).to_be_visible()
        self.assertEqual(self.problems(), [])

    def test_a_sample_leads_to_the_collection(self):
        self.add(definition(editions=tuple(str(y) for y in range(2016, 2025))), {str(y): [f"a{y}-{i}.test" for i in range(9)] for y in range(2016, 2025)})
        page = self.visit(self.ann, "#/awards")
        page.get_by_role("listitem").filter(has_text="Demo Awards").get_by_role("button", name=re.compile("Collect")).click()
        expect(page.get_by_text(re.compile("A sample checks only Year 2016"))).to_be_visible()
        page.get_by_role("button", name="Try a sample").click()
        expect(page.get_by_label("Your searches and collections").get_by_text("Starting…")).to_be_visible()
        self.play()
        expect(page.get_by_role("heading", name="Sample ready")).to_be_visible(timeout=20_000)
        main = page.locator("main")
        expect(main.get_by_text("https://a2016-0.test/")).to_be_visible()
        expect(main.get_by_text(re.compile("Nothing was saved")).first).to_be_visible()
        self.assertEqual(main.get_by_role("button", name="Review websites").count(), 0)
        page.get_by_role("button", name="Edit editions").click()
        expect(page.get_by_text("9 editions selected")).to_be_visible()
        page.go_back()
        page.get_by_role("button", name="Collect 9 editions").click()
        expect(page.get_by_role("heading", name="Collecting websites")).to_be_visible()
        self.play()
        expect(page.get_by_role("heading", name="81 websites found")).to_be_visible(timeout=20_000)
        self.assertEqual(self.problems(), [])

    def test_an_edition_that_failed_says_why_and_can_be_tried_again(self):
        self.one_award({"2024": ["a.test"]})
        self.web.pages["https://demo.awards.test/2025"] = "<title>Robot Challenge Screen</title><p>Checking the site connection security</p>"
        page = self.visit(self.ann)
        done = self.quiet_collection(page)
        page.goto(f"{self.address}/#/collection/{done}")
        expect(page.get_by_role("heading", name="1 website found")).to_be_visible()
        expect(page.get_by_text(re.compile("refused our server"))).to_be_visible()
        expect(page.get_by_text(re.compile("Collect it with the desktop app"))).to_be_visible()
        page.get_by_role("button", name=re.compile("^Try 1 incomplete edition again")).click()
        expect(page.get_by_role("checkbox", name=re.compile("Year 2025"))).to_be_checked()
        expect(page.get_by_role("checkbox", name=re.compile("Year 2024"))).not_to_be_checked()

    def quiet_collection(self, page, *chosen):
        """Collected before the page looks, without its help."""
        job = self.ask(*(chosen or ("demo",)), page=self.page).json()["id"]
        self.play()
        return job

    def test_what_was_chosen_survives_the_tabs(self):
        self.one_award()
        page = self.visit(self.ann, "#/awards")
        self.tick(page, "Demo Awards")
        page.get_by_role("button", name=re.compile("^Choose editions")).click()
        page.get_by_role("checkbox", name=re.compile("Year 2024")).uncheck()
        for tab in ("Results", "Settings", "Find contacts"):
            page.get_by_role("navigation").get_by_role("link", name=tab).click()
        page.get_by_role("navigation").get_by_role("link", name="Award library").click()
        expect(page.get_by_text("1 edition selected")).to_be_visible()
        page.get_by_role("checkbox", name=re.compile("Year 2025")).uncheck()
        page.get_by_role("button", name=re.compile("^Collect")).click()
        expect(page.get_by_text("Tick at least one edition.")).to_be_visible()
        self.assertEqual(self.containers.launched, [])

    def test_somebody_changed_the_award_meanwhile(self):
        self.one_award()
        page = self.visit(self.ann, "#/awards")
        self.tick(page, "Demo Awards")
        page.get_by_role("button", name=re.compile("^Choose editions")).click()
        expect(page.get_by_text("2 editions selected")).to_be_visible()
        page.wait_for_load_state("networkidle")
        with self.store.as_user(self.ben) as conn:
            conn.execute("SELECT app.save_award('demo', 1, %s, 'edited')", (json.dumps(definition(editions=("2025", "2026"))),))
        page.get_by_role("button", name="Collect 2 editions").click()
        expect(page.get_by_text(re.compile("was changed by somebody")).first).to_be_visible()
        self.assertEqual(self.containers.launched, [])
        expect(page.get_by_role("checkbox", name=re.compile("Year 2025"))).to_be_checked()
        expect(page.get_by_role("checkbox", name=re.compile("Year 2024"))).to_have_count(0)
        expect(page.get_by_text("1 edition selected")).to_be_visible()

    def test_a_change_that_arrives_by_itself_is_said_too(self):
        self.one_award()
        page = self.visit(self.ann, "#/awards")
        self.tick(page, "Demo Awards")
        page.get_by_role("button", name=re.compile("^Choose editions")).click()
        expect(page.get_by_text("2 editions selected")).to_be_visible()
        page.get_by_role("link", name="Settings").click()
        with self.store.as_user(self.ben) as conn:
            conn.execute("SELECT app.save_award('demo', 1, %s, 'edited')", (json.dumps(definition(editions=("2025", "2026"))),))
        page.get_by_role("navigation").get_by_role("link", name="Award library").click()
        expect(page.get_by_text(re.compile("was changed by somebody")).first).to_be_visible()
        expect(page.get_by_text("1 edition selected")).to_be_visible()
        page.get_by_role("button", name="Collect 1 edition").click()
        expect(page.get_by_role("heading", name="Collecting websites")).to_be_visible()

    def test_a_new_reuse_age_keeps_the_review_of_an_award(self):
        self.one_award()
        page = self.visit(self.ann)
        done = self.quiet_collection(page)
        page.goto(f"{self.address}/#/collection/{done}")
        page.get_by_role("button", name="Review websites").click()
        expect(page.get_by_text("From 1 award · 2 editions")).to_be_visible()
        page.get_by_role("link", name="Settings").click()
        page.get_by_label("Reuse a result for this many days").fill("30")
        page.get_by_role("button", name="Save settings").click()
        page.get_by_text("Settings saved.").wait_for()
        page.get_by_role("navigation").get_by_role("link", name="Find contacts").click()
        expect(page.get_by_text("From 1 award · 2 editions")).to_be_visible()
        expect(page.get_by_text("3 unique websites")).to_be_visible()

    def test_winners_pages_are_set_up_for_everyone(self):
        page = self.visit(self.ann, "#/awards")
        row = page.get_by_role("listitem").filter(has_text="IBPA Book Awards")
        expect(row.get_by_text("Needs a winners page")).to_be_visible()
        row.get_by_role("button", name=re.compile("Set up")).click()
        box = page.get_by_label(re.compile("Winners pages"))
        box.fill("https://elsewhere.test/winners")
        page.get_by_role("button", name=re.compile("^Save")).click()
        expect(page.get_by_text(re.compile("Line 1"))).to_be_visible()
        expect(box).to_have_value("https://elsewhere.test/winners")
        box.fill("https://ibpabookaward.org/winners")
        page.get_by_role("button", name=re.compile("^Save")).click()
        expect(row.get_by_text("Ready to collect", exact=True)).to_be_visible()
        other = self.visit(self.ben, "#/awards")
        expect(other.get_by_role("listitem").filter(has_text="IBPA Book Awards").get_by_text("Ready to collect")).to_be_visible()

    def test_names_that_look_like_code(self):
        self.add(definition("odd", ("x",), name="A + B <img src=x onerror=alert(1)> Awards"), {"x": ["a.test", 404]})
        page = self.visit(self.ann)
        done = self.quiet_collection(page, "odd")
        for hash in ("#/awards", f"#/collection/{done}"):
            page.goto(f"{self.address}/{hash}")
            expect(page.locator("main").get_by_text("A + B <img src=x onerror=alert(1)> Awards").first).to_be_visible()
        page.get_by_role("button", name="Review websites").click()
        expect(page.locator("main").get_by_text("A + B <img src=x onerror=alert(1)> Awards").first).to_be_visible()
        self.assertEqual(page.locator("main img").count(), 0)
        self.assertEqual(self.trouble, [])

    def test_an_idle_library_asks_nothing(self):
        self.one_award()
        page = self.visit(self.ann, "#/awards")
        page.get_by_text("Demo Awards").first.wait_for()
        page.wait_for_load_state("networkidle")
        asked = []
        page.on("request", lambda r: asked.append(r.url))
        page.wait_for_timeout(11_000)
        self.assertEqual(asked, [])

    def test_the_sizes_and_both_colours(self):
        self.owners_example()
        self.add(definition("long", ("x",), name="The Exceptionally Long Name Of An Independent Publishers And Librarians Award " * 1), {"x": ["a.test"]})
        for scheme in ("light", "dark"):
            page = self.visit(self.ann, color_scheme=scheme)
            if scheme == "light":
                done = self.quiet_collection(page, "bookfest", "pageturner")
                sample = self.ask("long", page=self.page, sample=True).json()["id"]
                self.play()
                review = self.page.post("/api/awards/review", json={"job": done}).json()["id"]
            for width, height in ((1000, 700), (720, 520), (390, 800)):
                page.set_viewport_size({"width": width, "height": height})
                for hash in ("#/awards", "#/choose", f"#/collection/{done}", f"#/collection/{sample}", f"#/review/{review}", "#/find"):
                    with self.subTest(f"{scheme} {width} {hash[:12]}"):
                        page.goto(f"{self.address}/{hash}")
                        page.get_by_role("heading", level=1).wait_for()
                        page.wait_for_load_state("networkidle")
                        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                        self.assertLess(page.locator("header").bounding_box()["height"], height * 0.45)


class TestAwardsSafari(AwardPage):
    engine = "webkit"
    quiet_collection = TestAwards.quiet_collection
    test_from_two_awards_to_finding_contacts = TestAwards.test_from_two_awards_to_finding_contacts
    test_a_sample_leads_to_the_collection = TestAwards.test_a_sample_leads_to_the_collection
    test_the_sizes_and_both_colours = TestAwards.test_the_sizes_and_both_colours


class TestAwardsFirefox(TestAwardsSafari):
    engine = "firefox"
