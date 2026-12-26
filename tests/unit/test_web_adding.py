"""Adding an award on the web: discovery that stops at a question and goes on from saved pages, with the
real routes, the real container and a real Postgres, over the desktop's own made-up award sites. No
network, no browser, no Claude. Skipped without TEST_DATABASE_URL."""

import asyncio
import json
import re
import time
import uuid
from collections import Counter
from unittest.mock import patch

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")

from author_crawler import analyze, awards, discovering  # noqa: E402
from author_crawler.scrapers import discover as dsc  # noqa: E402
from author_crawler.scrapers.fetch import FetchError  # noqa: E402
from author_crawler.web import library  # noqa: E402
from tests import sites  # noqa: E402
from tests.fakes import FakeFetcher  # noqa: E402
from tests.unit.test_relabel import BOOKS, SHARED, book_site, book_url  # noqa: E402
from tests.unit.test_web_collect import CollectBase  # noqa: E402

AMBIGUOUS = sites.ambiguous_site()
AMBIGUOUS.authors = {sites.author_site(i) for i in range(6)}
SITES = {"paged": sites.paged_site(), "offset": sites.offset_site(), "years": sites.year_site(), "listing": sites.one_layer_site(), "categories": sites.category_site(),
         "overview": sites.overview_site(), "ambiguous": AMBIGUOUS, "byline": sites.byline_site(), "labelled": sites.byline_site(labelled=True), "repeated": sites.repeated_author_site(),
         "home": sites.plain_home_site(), "menu": sites.menu_only_site()}


def picks(site, question):
    """What somebody who knows the authors answers."""
    if question["kind"] == "extract":
        return {"picks": {p["page"]: next((i for i, l in enumerate(p["links"]) if l["url"] in site.authors), -1) for p in question["pages"]}, "index": None}
    for end in ("/annual-contest/", "/2nd-annual-winners/", "/books/"):
        for i, link in enumerate(question["links"]):
            if link["url"].endswith(end):
                return {"picks": None, "index": i}
    return {"picks": None, "index": -1}


class AddingBase(CollectBase):
    def setUp(self):
        super().setUp()
        self.fetched, self.site, self.hang = Counter(), AMBIGUOUS, None
        for p in (patch.object(dsc, "make_fetchers", side_effect=lambda browser: self.fetchers()),
                  patch.object(analyze, "AsyncAnthropic", side_effect=AssertionError("Claude is not asked here"))):
            p.start()
            self.addCleanup(p.stop)

    def fetchers(self):
        test = self

        class Counting(FakeFetcher):
            async def fetch(self, url):
                test.fetched[self.kind, url] += 1
                if test.hang and test.hang(url):
                    await asyncio.sleep(60)
                return await super().fetch(url)
        out = {}
        for kind in ("requests", "browser"):
            out[kind] = Counting(self.site.pages, getattr(self.site, "errors", None))
            out[kind].kind = kind
        return out

    def new(self, name="Harbor Book Prize", url=None, page=None, key=None):
        return (page or self.page).post("/api/discoveries", json={"url": self.site.start if url is None else url, "name": name}, headers={"Idempotency-Key": key or uuid.uuid4().hex})

    def see(self, id, page=None):
        reply = (page or self.page).get(f"/api/discoveries/{id}")
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def tell(self, view, what, page=None, key=None, **body):
        return (page or self.page).post(f"/api/discoveries/{view['id']}/{what}", json=body or None, headers={"Idempotency-Key": key or uuid.uuid4().hex})

    def answer(self, view, page=None, key=None, **change):
        return self.tell(view, "answer", page, key, **{"question_id": view["question"]["id"], **picks(self.site, view["question"]), **change})

    def to_question(self):
        view = self.new().json()
        self.play()
        view = self.see(view["id"])
        self.assertEqual(view["state"], "question", view)
        return view

    def to_result(self, view=None):
        view = view or self.new().json()
        self.play()
        view, asked = self.see(view["id"]), []
        while view["state"] == "question":
            asked.append(view["question"]["kind"])
            self.assertLess(len(asked), 6)
            reply = self.answer(view)
            self.assertEqual(reply.status_code, 200, reply.text)
            self.play()
            view = self.see(view["id"])
        return view, asked

    def recipe(self, id):
        return self.rows(self.ann, "SELECT recipe FROM app.discoveries WHERE id = %s", uuid.UUID(id))[0]["recipe"]


class TestSameAsTheDesktop(AddingBase):
    def on_the_desktop(self):
        """The desktop's own discovery of this site: (recipe, rows, question kinds, its Discoverer)."""
        found, asked = discovering.Discoverer(), []
        with patch.object(awards, "library", return_value=awards.Library(())):
            found.start(self.site.start, "Harbor Book Prize", False)
            until = time.monotonic() + 20
            while found.busy and time.monotonic() < until:
                question = found.snapshot()["question"]
                if question:
                    asked.append(question["kind"])
                    found.answer(question["id"], picks(self.site, question))
                time.sleep(0.005)
            found.join(5)
        snap, recipe = found.snapshot(), None
        if found.pending:
            recipe = {k: v for k, v in found.pending["recipe"].items() if k not in ("discovery", "name", "concurrency", "delay")}
        return recipe, ((snap["result"] or {}).get("sample") or {}).get("rows", []), asked, found

    def test_every_made_up_site_both_ways_and_no_page_twice(self):
        asked_somewhere, ready = Counter(), 0
        for name, site in SITES.items():
            with self.subTest(name):
                self.site = site
                theirs, rows, asked, _ = self.on_the_desktop()
                self.fetched.clear()
                with self.store.as_user(self.ann) as conn:
                    conn.execute("DELETE FROM app.discoveries")
                    conn.execute("DELETE FROM app.discovery_starts")
                view, ours_asked = self.to_result()
                self.assertEqual(ours_asked, asked)
                self.assertEqual([k for k, n in self.fetched.items() if n > 1], [])
                self.assertEqual(self.recipe(view["id"]) is None, theirs is None)
                if theirs:
                    ours = self.recipe(view["id"])
                    self.assertEqual({k: v for k, v in awards.recipe_to_dict(awards.load_recipe(ours)).items() if k not in ("name", "concurrency", "delay")},
                                     {k: v for k, v in awards.recipe_to_dict(awards.load_recipe({"name": "x", **theirs})).items() if k not in ("name", "concurrency", "delay")})
                    self.assertEqual(view["result"]["sample"]["rows"], rows)
                    ready += view["result"]["ready"]
                asked_somewhere.update(asked)
                self.assertNotIn("How the pages are read", json.dumps(view))
        self.assertGreaterEqual(ready, 8)
        self.assertGreater(asked_somewhere["extract"], 0)
        self.assertGreater(asked_somewhere["structure"], 0)

    def corrected_both_ways(self, choose):
        """The same correction on the desktop and here: (its Discoverer's snapshot, our view)."""
        _, _, _, desk = self.on_the_desktop()
        view, _ = self.to_result()
        labels = {p["page"]: value for p in view["result"]["pages"] if (value := choose(p)) is not False}
        self.assertTrue(labels)
        desk.check(desk.snapshot()["token"], labels)
        desk.join(20)
        self.fetched.clear()
        reply = self.tell(view, "check", revision=view["revision"], labels=labels)
        self.assertEqual(reply.status_code, 200, reply.text)
        self.play()
        after, snap = self.see(view["id"]), desk.snapshot()
        self.assertLessEqual(max(self.fetched.values(), default=0), 1)
        self.assertIsNone(snap["check"])
        self.assertIsNone(after["check"])
        self.assertTrue(after["result"]["ready"])
        for part in ("rule", "changes", "conflicts", "labels_used"):
            self.assertEqual(after["result"][part], snap["result"][part], part)
        self.assertEqual(after["result"]["sample"]["rows"], snap["result"]["sample"]["rows"])
        self.assertEqual(after["revision"], view["revision"] + 1)
        return after

    def test_a_correction_gives_the_desktops_rule(self):
        """Somebody takes the first link everywhere, sees publishers in the sample, and corrects those."""
        pages = {url: html.replace(SHARED, "Go to the page") for url, html in book_site(books=5).items()}
        self.site = sites.Site(pages, BOOKS, {sites.author_site(i) for i in range(4)} | {sites.publisher_site(4)})
        authors = {book_url(i): sites.author_site(i) for i in range(5)}
        after = self.corrected_both_ways(lambda p: authors[p["page"]] if p["current"] != authors[p["page"]] else False)
        self.assertEqual({r["website"] for r in after["result"]["sample"]["rows"]}, set(authors.values()))
        self.assertIn("changed", {c["status"] for c in after["result"]["changes"]})

    def test_a_listing_without_a_link_that_is_no_authors(self):
        self.site = SITES["listing"]
        gone = sites.author_site(3)
        after = self.corrected_both_ways(lambda p: {l["url"]: l["url"] != gone for l in p["links"]})
        self.assertEqual([c["old"] for c in after["result"]["changes"] if c["status"] == "removed"], [gone])
        award = self.tell(after, "save", revision=after["revision"]).json()["award"]
        self.web.pages = self.site.pages
        self.assertEqual(self.collect(award["id"])["websites"], 11)


class TestTheQuestion(AddingBase):
    def test_an_open_question_holds_no_place_and_costs_nothing(self):
        view = self.to_question()
        self.assertEqual(view["job"]["state"], "done")
        self.assertEqual((view["job"]["outcome"], view["job"]["cost"], view["job"]["title"]), ("question", 0, "Harbor Book Prize"))
        self.clean()
        self.assertEqual([self.start(u, "x")["state"] for u in (self.ben, self.cat)], ["running", "running"])
        reply = self.answer(view).json()
        self.assertEqual((reply["state"], reply["job"]["state"], reply["job"]["position"]), ("working", "queued", 1))      # the answer is kept while it waits
        self.assertEqual(self.rows(self.ann, "SELECT 1 FROM app.paid_calls"), [])

    def test_an_answer_needs_every_page_and_fits(self):
        view, launched = self.to_question(), len(self.containers.launched)
        self.assertEqual(self.answer({**view, "question": {**view["question"], "id": "f" * 64}}).status_code, 409)      # to another question
        pages = [p["page"] for p in view["question"]["pages"]]
        some = dict.fromkeys(pages[:-2], 0)
        for body, says in (({"picks": some}, "2 questions still need an answer"), ({"picks": None}, "still need"), ({"picks": {**dict.fromkeys(pages, 0), "https://x.test/": 0}}, None),
                           ({"picks": dict.fromkeys(pages, 99)}, None), ({"picks": dict.fromkeys(pages, -2)}, None), ({"picks": dict.fromkeys(pages, "0")}, None)):
            reply = self.answer(view, **body)
            self.assertEqual(reply.status_code, 422, body)
            if says:
                self.assertIn(says, reply.json()["detail"])
        self.assertEqual(self.see(view["id"])["question"], view["question"])
        self.assertEqual(len(self.containers.launched), launched)

    def test_a_double_click_and_a_late_answer(self):
        view = self.to_question()
        first, second = self.answer(view, key="click-0001"), self.answer(view, key="click-0001")
        self.assertEqual((first.status_code, second.status_code, first.json()["job"]["id"]), (200, 200, second.json()["job"]["id"]))
        late = self.answer(view)
        self.assertEqual((late.status_code, late.json()["discovery"]["state"]), (409, "working"))
        self.assertEqual(self.answer({**view, "question": {**view["question"], "id": "f" * 64}}).status_code, 409)
        self.play()
        self.assertEqual(self.see(view["id"])["state"], "result")

    def test_an_old_answer_is_never_given_to_another_question(self):
        """The saved pages can't change; if they did, the question would be another one, and is asked."""
        view = self.to_question()
        asked = view["question"]["pages"][0]["page"]
        with self.store.as_user(self.ann) as conn:
            changed = conn.execute("UPDATE app.discovery_pages SET html = replace(html, %s, %s) WHERE url = %s", ("https://jane-doe-books.test/", "https://somebody-else.test/", asked)).rowcount
            self.assertEqual(changed, 1)
        self.answer(view)
        self.play()
        after = self.see(view["id"])
        self.assertEqual(after["state"], "question")
        self.assertNotEqual(after["question"]["id"], view["question"]["id"])

    def test_none_of_these_everywhere_ends_without_a_loop(self):
        view = self.to_question()
        self.answer(view, picks={p["page"]: -1 for p in view["question"]["pages"]})
        self.play()
        after = self.see(view["id"])
        self.assertIn(after["state"], ("result", "failed"))
        self.assertFalse((after["result"] or {}).get("ready"))
        self.assertEqual(after["job"]["outcome"], "nothing")
        self.assertEqual(self.tell(after, "save", revision=after["revision"]).status_code, 409)
        self.assertEqual(self.tell(after, "again").status_code, 200)
        self.play()
        self.assertEqual(self.see(view["id"])["state"], "question")      # and can be answered otherwise


    def test_the_made_up_award_of_the_test_service(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from author_crawler.web import pilot
        app = FastAPI()
        app.include_router(pilot._fake)
        site, host = TestClient(app), "https://service.test"
        paths = ["/fake/newaward/", *(f"/fake/newaward/book/{n}/" for n in range(31, 39))]
        with patch.dict("os.environ", {"FAKE_AUTHORS_URL": "https://authors.test"}):
            pages = {host + path: site.get(path).text for path in paths}
        authors = {l for html in pages.values() for l in re.findall(r'class="first"><a href="([^"]+)"', html)}
        self.assertEqual(len(authors), 8)
        self.site = sites.Site(pages, host + paths[0], authors)
        view, asked = self.to_result()
        self.assertEqual((asked, view["result"]["ready"], view["result"]["confidence"] != "low"), (["extract"], True, True))
        self.assertLessEqual({r["website"] for r in view["result"]["sample"]["rows"]}, authors)


class TestPrivacy(AddingBase):
    def test_nobody_elses(self):
        view = self.to_question()
        answer = {"question_id": view["question"]["id"], **picks(self.site, view["question"])}
        for reply in (self.other.get(f"/api/discoveries/{view['id']}"), self.tell(view, "answer", self.other, **answer), self.tell(view, "check", self.other, revision=1, labels={"https://a.test": None}),
                      self.tell(view, "again", self.other), self.tell(view, "save", self.other, revision=1), self.other.delete(f"/api/discoveries/{view['id']}"),
                      self.other.get("/api/discoveries/7")):
            self.assertEqual((reply.status_code, reply.json()), (404, {"detail": "not found"}))
        self.assertEqual(self.other.get("/api/discoveries").json(), {"discoveries": []})
        self.assertEqual(self.other.get("/api/jobs").json(), {"jobs": []})
        self.assertEqual(self.rows(self.ben, "SELECT 1 FROM app.discovery_pages"), [])
        self.assertEqual(self.see(view["id"])["question"], view["question"])
        self.page.cookies.clear()
        self.assertEqual({self.page.get("/api/discoveries").status_code, self.new().status_code, self.answer(view).status_code}, {401})

    def test_only_the_setup_is_shared_and_only_when_approved(self):
        self.site = sites.byline_site()
        view, _ = self.to_result()
        self.assertTrue(view["result"]["ready"], view["result"])
        self.assertEqual(len(self.other.get("/api/awards").json()["awards"]), len(awards.builtin_awards()))
        saved = self.tell(view, "save", revision=view["revision"])
        self.assertEqual(saved.status_code, 200, saved.text)
        award = saved.json()["award"]
        self.assertEqual((award["name"], award["origin"], award["version"]), ("Harbor Book Prize", "added", 1))
        theirs = self.listed(award["id"], self.other)
        self.assertIsNone(theirs["saved"])
        stored = json.dumps(self.rows(self.ben, "SELECT definition FROM app.award_versions")[0]["definition"])
        for private in ("discovery", "jane-doe-books", "answers"):
            self.assertNotIn(private, stored)
        for table in ("discoveries", "discovery_pages"):
            self.assertEqual(self.rows(self.ann, f"SELECT 1 FROM app.{table}"), [])
        self.assertEqual(self.tell(view, "save", revision=view["revision"]).status_code, 404)      # a lost reply, sent again
        self.assertEqual(len(self.rows(self.ben, "SELECT 1 FROM app.award_versions")), 1)
        self.web.pages = self.site.pages
        self.assertEqual(self.collect(award["id"], page=self.other)["websites"], 6)      # B collects with it

    def test_two_people_add_the_same_site(self):
        self.site = sites.byline_site()
        view, _ = self.to_result()
        with self.store.as_user(self.ben) as conn, library.opened(conn) as shelf:
            library.save(conn, shelf, awards.load_award({"format": "author-crawler-award", "version": 1, "id": "award", "name": "Theirs", "site": sites.HOST, "recipe": self.recipe(view["id"])}), "added")
        mine = self.tell(view, "save", revision=view["revision"]).json()["award"]
        self.assertEqual((mine["id"], self.listed("award")["name"]), ("award_2", "Theirs"))


class TestInterrupted(AddingBase):
    def test_a_dead_container_goes_on_from_the_saved_pages(self):
        view = self.new().json()
        self.hang = lambda url: "/book/lin-park" in url
        kind, attempt, token, _ = self.containers.launched[-1]

        async def killed():
            task = asyncio.create_task(self.container_main(attempt, token))
            await asyncio.sleep(1.5)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        asyncio.run(killed())
        self.ran, self.hang = len(self.containers.launched), None
        read = {r["url"] for r in self.rows(self.ann, "SELECT url FROM app.discovery_pages")}
        self.assertGreaterEqual(len(read), 1)
        self.expire()
        self.jobs.sweep()
        self.fetched.clear()
        self.play()
        self.assertEqual(self.see(view["id"])["state"], "question")
        self.assertEqual({url for _, url in self.fetched} & read, set())

    def test_stop_and_again(self):
        view = self.to_question()
        self.answer(view)
        self.assertEqual(self.page.post(f"/api/jobs/{self.see(view['id'])['job']['id']}/stop").json()["state"], "stopped")
        stopped = self.see(view["id"])
        self.assertEqual((stopped["state"], stopped["result"]), ("stopped", None))
        self.ran = len(self.containers.launched)
        self.fetched.clear()
        self.assertEqual(self.tell(stopped, "again").status_code, 200)
        self.play()
        self.assertEqual(self.see(view["id"])["state"], "result")      # the answer was kept
        self.assertEqual(sum(n for (_, url), n in self.fetched.items() if "/book/" in url and url in self.site.pages and "press" not in url and self.fetched[_, url] > 1), 0)

    def test_a_check_that_dies_or_finds_nothing_keeps_the_sample(self):
        self.site = sites.byline_site()
        view, _ = self.to_result()
        page = view["result"]["pages"][0]
        wrong = next(l["url"] for l in page["links"] if l["url"] != page["current"])
        old = self.tell(view, "check", revision=view["revision"] + 1, labels={page["page"]: wrong})
        self.assertEqual((old.status_code, old.json()["discovery"]["revision"]), (409, view["revision"]))
        for labels in ({"https://not-here.test/": None}, {page["page"]: "https://not-offered.test/"}, {}):
            self.assertEqual(self.tell(view, "check", revision=view["revision"], labels=labels).status_code, 422, labels)
        self.assertEqual(self.tell(view, "check", revision=view["revision"], labels={page["page"]: wrong}).status_code, 200)
        self.play()
        after = self.see(view["id"])      # one page to the publisher, the rest to the author: no rule does that
        self.assertEqual((after["state"], after["result"]["sample"]["rows"]), ("result", view["result"]["sample"]["rows"]))
        self.assertTrue(after["check"]["reason"])
        self.assertEqual(self.tell(after, "check", revision=after["revision"], labels={page["page"]: wrong}).status_code, 200)
        self.page.post(f"/api/jobs/{self.see(view['id'])['job']['id']}/stop")
        self.assertEqual(self.see(view["id"])["state"], "result")

    def test_discard_while_it_reads(self):
        view = self.new().json()
        self.assertEqual(self.page.delete(f"/api/discoveries/{view['id']}").status_code, 204)
        self.assertEqual(self.page.get(f"/api/discoveries/{view['id']}").status_code, 404)
        self.play()      # its container finds nobody
        self.clean()

    def test_deactivating_ends_it(self):
        self.new()
        with self.owner() as conn:
            conn.execute("UPDATE app.users SET active = false WHERE id = %s", (self.ann,))
        self.assertEqual(self.rows(self.ann, "SELECT state FROM app.discoveries")[0]["state"], "stopped")


class TestLimits(AddingBase):
    def test_what_is_asked_for(self):
        for name, url in (("", "https://a.test/w"), ("x" * 81, "https://a.test/w"), ("A", "ftp://a.test"), ("A", "javascript:alert(1)"), ("A", "https://a b.test"), ("A", ""), ("A\x00", "https://a.test/w")):
            with self.subTest(name=name[:5], url=url):
                self.assertEqual(self.new(name, url).status_code, 422)
        self.assertEqual(self.page.post("/api/discoveries", json={"url": "https://a.test/w", "name": "A"}).status_code, 422)      # no Idempotency-Key
        self.assertEqual(self.containers.launched, [])

    def test_five_unfinished_and_twenty_steps_an_hour(self):
        views = [self.new(f"Award {n}").json() for n in range(5)]
        self.assertEqual(self.new("One more").status_code, 409)
        self.assertEqual(self.page.delete(f"/api/discoveries/{views[0]['id']}").status_code, 204)
        self.assertEqual(self.new("One more").status_code, 201)
        for _ in range(14):
            self.page.delete(f"/api/discoveries/{self.page.get('/api/discoveries').json()['discoveries'][0]['id']}")
            self.assertEqual(self.new().status_code, 201)
        self.page.delete(f"/api/discoveries/{self.page.get('/api/discoveries').json()['discoveries'][0]['id']}")
        self.assertEqual(self.new().status_code, 409)      # also after discarding them
        self.assertEqual(self.new(page=self.other).status_code, 201)

    def test_two_weeks_untouched(self):
        view = self.to_question()
        for days, left in ((13, 1), (15, 0)):
            with self.store.as_user(self.ann) as conn:
                conn.execute("UPDATE app.discoveries SET updated_at = now() - make_interval(days => %s)", (days,))
            self.assertEqual(len(self.page.get("/api/discoveries").json()["discoveries"]), left)
        self.assertEqual(self.page.get(f"/api/discoveries/{view['id']}").status_code, 404)
        self.assertEqual(self.rows(self.ann, "SELECT 1 FROM app.discovery_pages"), [])

    def test_a_site_that_refuses(self):
        wall = "<title>Robot Challenge Screen</title><p>Checking the site connection security</p>"
        for site in (sites.Site({"https://wall.test/w": wall}, "https://wall.test/w"), sites.Site({}, "https://deny.test/w")):
            site.errors = {"https://deny.test/w": FetchError("HTTP 403", status=403)}
            self.site = site
            view = self.new().json()
            self.play()
            after = self.see(view["id"])
            self.assertEqual((after["state"], after["job"]["outcome"]), ("failed", "nothing"))
            self.assertIn("refused our server", after["error"])
            self.assertIn("desktop app", after["error"])


class TestALyingContainer(AddingBase):
    RESULT = {"rule": "", "confidence": "high", "reason": "", "sample": {"total": 1, "pages_fetched": 1, "failed": 0, "no_match": 0, "ambiguous": 0, "publishers": []},
              "pairs": [["https://a.test/", "https://award.test/x"]], "pages": [], "findings": [], "unsettled": [], "conflicts": [], "unchecked": [], "warnings": []}

    def recipe_for(self, site=sites.HOST, **change):
        return {"name": "x", "site": site, "fetcher": "requests", "seeds": {"urls": [f"{site}/books/"]}, "layers": [],
                "extract": {"per_page": "one", "rule": {"type": "link_text", "text": "website"}}, **change}

    def working(self):
        view = self.new().json()
        claim, call = self.hand()
        self.assertEqual(claim["phase"], "discover")
        self.assertIsNone(claim.get("key_version"))
        return view, call

    def test_recipes_that_are_not_accepted(self):
        bad = {"another site": self.recipe_for("https://elsewhere.test"), "a guess": self.recipe_for(extract={"per_page": "one", "rule": {"type": "first_external"}}),
               "unknown keys": self.recipe_for(run="rm -rf"), "a bad regex": self.recipe_for(layers=[{"follow": {"type": "url", "url_regex": "("}}]), "no recipe": {"x": 1},
               "a billion editions": self.recipe_for(seeds={"template": f"{sites.HOST}/{{n}}", "vars": {"n": {"range": [1, 10**9]}}}), "pages elsewhere": self.recipe_for(seeds={"urls": ["https://elsewhere.test/"]})}
        for name, recipe in bad.items():
            with self.subTest(name):
                with self.store.as_user(self.ann) as conn:
                    conn.execute("DELETE FROM app.discoveries")
                    conn.execute("DELETE FROM app.discovery_starts")
                view, call = self.working()
                self.assertEqual(call("found", recipe=recipe, **self.RESULT).status_code, 200)
                call("finish", outcome="done")
                after = self.see(view["id"])
                self.assertFalse((after["result"] or {}).get("ready"))
                self.assertIsNone(self.recipe(view["id"]))
                self.assertEqual(self.tell(after, "save", revision=after["revision"]).status_code, 409)

    def test_it_does_not_set_the_pace_or_the_id(self):
        view, call = self.working()
        self.assertEqual(call("found", recipe=self.recipe_for(name="bookfest", concurrency=20), **self.RESULT).status_code, 200)
        stored = self.recipe(view["id"])
        self.assertNotEqual(stored.get("concurrency"), 20)
        self.assertEqual(self.tell(view, "save", revision=1).json()["award"]["id"], "award")

    def test_a_check_changes_the_authors_link_and_nothing_else(self):
        self.site = sites.byline_site()
        view, _ = self.to_result()
        before, page = self.recipe(view["id"]), view["result"]["pages"][0]
        rule = {"type": "css", "selector": "p.credit a"}
        for change, kept in (({"seeds": {"urls": [f"{sites.HOST}/elsewhere/"]}}, True), ({"layers": []}, True), ({"extract": {**before["extract"], "per_page": "many", "rule": rule}}, True),
                             ({"extract": {**before["extract"], "rule": rule}}, False)):
            with self.subTest(change):
                view = self.see(view["id"])
                self.assertEqual(self.tell(view, "check", revision=view["revision"], labels={page["page"]: page["current"]}).status_code, 200)
                _, call = self.hand()
                self.assertEqual(call("found", recipe={**before, **change}, **self.RESULT).status_code, 200)
                call("finish", outcome="done")
                self.assertEqual(self.recipe(view["id"]), before if kept else {**before, **change})
                self.assertEqual(bool(self.see(view["id"])["check"]), kept)

    def test_malformed_reports(self):
        view, call = self.working()
        link = {"url": "https://a.test/", "text": "", "label": "", "context": ""}
        extract = {"kind": "extract", "text": "?", "pages": [{"page": "https://award.test/b", "title": "", "links": [link]}]}
        for question in ({**extract, "pages": []}, {**extract, "pages": [{"page": "javascript:alert(1)", "title": "", "links": [link]}]}, {**extract, "pages": extract["pages"] * 31},
                         {**extract, "id": "mine"}, {**extract, "pages": [{"page": "https://award.test/b", "title": "x" * 9_999, "links": [link]}]},
                         {**extract, "pages": [{"page": "https://award.test/b", "title": "", "links": [{**link, "url": "data:text/html,x"}]}]}, {"kind": "other"}):
            self.assertEqual(call("asked", question=question).status_code, 422)
        for change in ({"pairs": [["https://a.test/"]]}, {"pairs": [["ftp://a.test/", "https://award.test/x"]]}, {"ready": True}, {"findings": [{"step": "x"}]}, {"confidence": "x" * 50}):
            self.assertEqual(call("found", recipe=None, **{**self.RESULT, **change}).status_code, 422, change)
        page = {"fetcher": "requests", "url": "https://award.test/p", "final_url": "https://award.test/p", "status": 200, "html": "x", "error": None, "error_status": None}
        for change in ({"html": None}, {"error": "both"}, {"html": "x" * 1_500_001}, {"url": "file:///etc/passwd"}, {"fetcher": "curl"}, {"html": "a\x00b"}):
            self.assertEqual(call("page", **{**page, **change}).status_code, 422, list(change))
        self.assertEqual(self.rows(self.ann, "SELECT 1 FROM app.discovery_pages"), [])
        self.assertEqual(self.see(view["id"])["state"], "working")

    def test_once_and_only_for_its_own(self):
        view, call = self.working()
        page = {"fetcher": "requests", "url": "https://award.test/p", "final_url": "https://award.test/p", "status": 200, "html": "first", "error": None, "error_status": None}
        self.assertEqual({call("page", **page).status_code, call("page", **{**page, "html": "second"}).status_code}, {200})
        self.assertEqual([r["html"] for r in self.rows(self.ann, "SELECT html FROM app.discovery_pages")], ["first"])
        for name, body in (("sites", {}), ("editions", {}), ("begin", {"n": 0}), ("results", {"results": []})):
            self.assertIn(call(name, **body).status_code, (409, 422), name)
        self.assertEqual(call("found", recipe=self.recipe_for(), **self.RESULT).status_code, 200)
        self.assertEqual(call("found", recipe=None, **self.RESULT).status_code, 200)      # again: changes nothing
        self.assertTrue(self.see(view["id"])["result"]["ready"])
        call("finish", outcome="done")
        self.assertEqual(call("page", **page).status_code, 409)
        self.start(self.ben, "x")
        _, theirs = self.hand()
        for name, body in (("discovery", {}), ("saved", {}), ("page", page), ("found", {"recipe": None, **self.RESULT})):
            self.assertIn(theirs(name, **body).status_code, (409, 422), name)

    def test_a_question_it_repeats_ends(self):
        view = self.to_question()
        question = {k: v for k, v in view["question"].items() if k != "id"}
        self.answer(view)
        _, call = self.hand()
        self.assertEqual(call("asked", question=question).status_code, 200)
        call("finish", outcome="done")
        after = self.see(view["id"])
        self.assertEqual((after["state"], after["question"]), ("failed", None))
        self.assertIn("kept asking", after["error"])
