"""Sharing awards on the web: import with its preview and conflicts, the shared file, history with names,
restore and remove, with the real routes and a real Postgres. Skipped without TEST_DATABASE_URL."""

import json
import threading
from unittest.mock import patch
from urllib.parse import quote

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")

from author_crawler import awards  # noqa: E402
from author_crawler.web import library  # noqa: E402
from tests.unit.test_web_collect import CollectBase, definition  # noqa: E402


class ShelfBase(CollectBase):
    def setUp(self):
        super().setUp()
        with self.owner() as conn:
            for user, name in ((self.ann, "Ann"), (self.ben, "Ben")):
                conn.execute("UPDATE app.users SET name = %s WHERE id = %s", (name, user))

    def send(self, file, page=None, name="demo.award.json", **query):
        data = file if isinstance(file, bytes) else json.dumps(file).encode()
        return (page or self.page).post("/api/awards/import", content=data, params=query,
                                        headers={"X-File-Name": quote(name), "Content-Type": "application/octet-stream"})

    def look(self, file, page=None):
        reply = self.send(file, page)
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def bring(self, file, choice="save", page=None):
        shown = self.look(file, page)
        self.assertIn(choice, shown["choices"], shown)
        reply = self.send(file, page, choice=choice, stamp=shown["stamp"])
        self.assertEqual(reply.status_code, 201, reply.text)
        return reply.json()["award"]

    def count(self):
        return self.rows(self.ann, "SELECT count(*) AS n FROM app.award_versions")[0]["n"]

    def past(self, award="demo", page=None):
        reply = (page or self.page).get(f"/api/awards/{award}/versions")
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def ids(self, page=None):
        return [a["id"] for a in (page or self.page).get("/api/awards").json()["awards"]]

    def gone(self, page=None):
        return (page or self.page).get("/api/awards").json()["removed"]

    def restore(self, award, version, to, page=None):
        return (page or self.page).post(f"/api/awards/{award}/restore", json={"version": version, "to": to})

    def remove(self, award, version, page=None):
        return (page or self.page).post(f"/api/awards/{award}/remove", json={"version": version})

    def shared(self, award, page=None):
        reply = (page or self.page).get(f"/api/awards/{award}/file")
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply

    def pages_added(self, *paths, award="ibpa"):
        now = self.listed(award)
        reply = self.page.post(f"/api/awards/{award}/start-pages", json={"version": now["version"], "text": "\n".join(now["site"] + p for p in paths)})
        self.assertEqual(reply.status_code, 200, reply.text)


class TestImport(ShelfBase):
    def test_a_new_award_and_the_same_file_again(self):
        file = definition(editions=tuple(str(y) for y in range(2010, 2022)))
        shown = self.look(file)
        self.assertEqual((shown["case"], shown["choices"], shown["version"], shown["removed"], shown["copy"]), ("new", ["save"], 0, None, None))
        self.assertEqual((shown["award"]["name"], shown["award"]["editions"], len(shown["award"]["first_labels"])), ("Demo Awards", 12, 10))
        self.assertEqual(self.count(), 0)      # looking writes nothing
        award = self.bring(file)
        self.assertEqual((award["origin"], award["version"], len(award["editions"])), ("added", 1, 12))
        self.assertIn("demo", self.ids(self.other))
        again = self.look(file, self.other)
        self.assertEqual((again["case"], again["choices"]), ("same_local", []))
        self.assertEqual(self.send(file, choice="save", stamp=again["stamp"]).status_code, 422)
        self.assertEqual(self.send(file, choice="save", stamp=shown["stamp"]).status_code, 409)      # a lost reply, sent again
        self.assertEqual(self.count(), 1)

    def test_every_shared_file_comes_back_as_it_is(self):
        self.add(definition())
        self.pages_added("/winners")
        for award in self.ids():
            with self.subTest(award):
                reply = self.shared(award)
                self.assertEqual(reply.headers["content-disposition"], f'attachment; filename="{award}.award.json"')
                self.assertIn(self.look(reply.content)["case"], ("same_builtin", "same_local"))
                self.assertEqual(set(reply.json()) - {"format", "version", "id", "name", "site", "editions", "based_on", "recipe"}, set())
        self.assertEqual(self.page.get("/api/awards/nothing/file").status_code, 404)

    def test_one_that_differs_can_replace_or_stand_beside(self):
        self.add(definition(), user=self.ben)
        file = definition(editions=("2025", "2026"), name="Demo Prize")
        shown = self.look(file)
        self.assertEqual((shown["case"], shown["choices"], shown["version"]), ("differs_local", ["replace", "keep_both"], 1))
        self.assertEqual((shown["last_change"]["by"], shown["last_change"]["you"]), ("Ben", False))
        differs = shown["comparison"]
        self.assertEqual((differs["only_in_file"], differs["only_here"], differs["in_both"], differs["name_same"], differs["recipe_same"]), (["Year 2026"], ["Year 2024"], ["Year 2025"], False, True))
        beside = self.bring(file, "keep_both")
        self.assertEqual((beside["id"], beside["name"]), ("demo_2", "Demo Prize (imported)"))
        shown = self.look(file)      # the very same file: only replacing is left
        self.assertEqual((shown["choices"], shown["copy"]), (["replace"], {"id": "demo_2", "name": "Demo Prize (imported)"}))
        self.assertEqual(self.send(file, choice="keep_both", stamp=shown["stamp"]).status_code, 422)
        self.assertEqual(self.bring(file, "replace")["version"], 2)
        self.assertEqual(self.look(file)["case"], "same_local")
        self.assertEqual(self.count(), 3)

    def test_what_counts_as_reading_the_site_differently(self):
        self.add(definition())
        file = definition(editions=("2026",))
        for change, same in (({}, True), ({"delay": 2}, True), ({"fetcher": "browser"}, False), ({"layers": []}, False), ({"extract": {**file["recipe"]["extract"], "rule": {"type": "link_text", "text": "home page"}}}, False)):
            with self.subTest(change):
                self.assertEqual(self.look({**file, "recipe": {**file["recipe"], **change}})["comparison"]["recipe_same"], same)
        theirs = self.shared("bookfest").json()
        years = next(iter(theirs["recipe"]["seeds"]["vars"]))
        for change, same in (({"vars": {**theirs["recipe"]["seeds"]["vars"], years: {"values": ["2019"]}}}, True), ({"template": theirs["recipe"]["seeds"]["template"] + "?x=1"}, False)):
            with self.subTest(change):
                self.assertEqual(self.look({**theirs, "recipe": {**theirs["recipe"], "seeds": {**theirs["recipe"]["seeds"], **change}}})["comparison"]["recipe_same"], same)

    def test_keeping_both_never_takes_a_removed_awards_id(self):
        self.add(definition())
        self.add(definition("demo_2"))
        self.assertEqual(self.remove("demo_2", 1).status_code, 200)
        self.assertEqual(self.bring(definition(editions=("2026",)), "keep_both")["id"], "demo_3")

    def test_a_built_in_replaced_and_brought_back(self):
        file = self.shared("bookfest").json()
        file["name"] = "The BookFest, ours"
        shown = self.look(file)
        self.assertEqual((shown["case"], shown["choices"], shown["comparison"]["name_same"], shown["comparison"]["recipe_same"]), ("differs_builtin", ["save"], False, True))
        self.assertEqual(self.bring(file)["origin"], "copy")
        self.assertEqual(self.remove("bookfest", 1).status_code, 422)
        back = self.restore("bookfest", 1, 0, self.other).json()
        self.assertEqual((back["origin"], back["name"], back["version"]), ("built in", "The BookFest", 2))
        self.assertEqual(self.gone(), [])
        past = self.past("bookfest")
        self.assertEqual([(v["change"], v["by"], v["removed"], v["usable"]) for v in past["versions"]], [("restored", "Ben", True, False), ("imported", "Ann", False, True)])
        self.assertTrue(past["built_in"])
        self.assertEqual(self.restore("bookfest", 2, 0).status_code, 422)      # it is already

    def test_winners_pages_are_merged_and_nothing_is_added_twice(self):
        self.pages_added("/2024", "/2025")
        file = self.shared("ibpa").json()
        self.pages_added("/2026")
        self.assertEqual(self.look(file)["case"], "same_local")      # all of its pages are there
        file["editions"][0] = {**file["editions"][0], "key": "other", "label": "Other", "urls": [file["site"] + "/2020"]}
        shown = self.look(file)
        self.assertTrue(shown["comparison"]["start_pages_kept"])
        self.assertEqual(len(self.bring(file, "replace")["editions"]), 4)
        self.assertEqual(self.look(file)["case"], "same_local")

    def test_adding_a_removed_award_again(self):
        self.add(definition())
        self.remove("demo", 1, self.other)
        shown = self.look(definition())
        self.assertEqual((shown["case"], shown["removed"]["by"], shown["removed"]["you"]), ("new", "Ben", False))
        self.assertEqual(self.bring(definition())["version"], 3)
        self.assertEqual(self.gone(), [])

    def test_the_library_changed_after_the_look(self):
        file = definition(editions=("2026",))
        shown = self.look(file)
        self.add(definition(), user=self.ben)
        reply = self.send(file, choice="save", stamp=shown["stamp"])
        self.assertEqual((reply.status_code, reply.json()["preview"]["case"]), (409, "differs_local"))
        self.assertIn("Nothing was saved", reply.json()["detail"])
        self.assertEqual(self.send(file, choice="replace").status_code, 409)      # without having looked
        other = self.send(definition(editions=("2027",)), choice="replace", stamp=reply.json()["preview"]["stamp"])
        self.assertEqual(other.status_code, 409)      # another file than the one looked at
        self.assertEqual(self.count(), 1)

    def test_two_at_the_same_moment(self):
        file, real, both = definition(), library.save, threading.Barrier(2, timeout=10)

        def together(*args):
            both.wait()
            return real(*args)
        shown, replies = self.look(file), []
        with patch.object(library, "save", side_effect=together):
            threads = [threading.Thread(target=lambda p=p: replies.append(self.send(file, p, choice="save", stamp=shown["stamp"]))) for p in (self.page, self.other)]
            [t.start() for t in threads]
            [t.join(30) for t in threads]
        self.assertEqual(sorted(r.status_code for r in replies), [201, 409])
        late = next(r for r in replies if r.status_code == 409).json()
        self.assertEqual((late["preview"]["case"], late["preview"]["choices"]), ("same_local", []))
        self.assertEqual(self.count(), 1)


class TestStrangeFiles(ShelfBase):
    def test_each_is_refused_by_name_and_writes_nothing(self):
        good = definition()
        recipe = good["recipe"]
        deep = b'{"format": ' + b"[" * 60_000 + b"]" * 60_000 + b"}"
        bad = {
            "empty": b"", "not json": b"PK\x03\x04", "not text": b"\xff\xfe{}", "a list": b"[]", "a text": b'"/etc/passwd"', "deep": deep, "nothing": {},
            "nul": {**good, "name": "a\x00b"}, "half a character": json.dumps(good).replace("Demo Awards", "\\ud800").encode(), "infinite": json.dumps(good).replace('"version": 1', '"version": Infinity').encode(),
            "newer": {**good, "version": 2}, "another format": {**good, "format": "x"}, "unknown key": {**good, "extra": 1}, "a path as recipe": {**good, "recipe": "/etc/passwd"},
            "private": {**good, "name": "ask jane@somewhere.test"}, "long id": definition("d" * 81), "reserved": definition("library", site="https://lib.awards.test"),
            "a shop": definition(site="https://www.amazon.com"), "off its site": {**good, "recipe": {**recipe, "seeds": {"urls": ["https://elsewhere.test/2024"]}}},
            "bad regex": {**good, "recipe": {**recipe, "layers": [{"follow": {"type": "url", "url_regex": "("}}]}},
            "nul in a rule": {**good, "recipe": {**recipe, "extract": {"per_page": "one", "rule": {"type": "link_text", "text": "web\x00site"}}}},
            "half a character in a rule": json.dumps(good).replace('"text": "website"', '"text": "web\\ud800"').encode(),
            "endless rule": {**good, "recipe": {**recipe, "extract": {"per_page": "one", "rule": {"type": "link_text", "text": "a " * 5_000}}}},
            "many": definition(editions=tuple(map(str, range(501)))), "endless word": {**good, "name": "a" * 100_000},
        }
        with self.assertNoLogs("author_crawler", "INFO"):
            for what, file in bad.items():
                with self.subTest(what):
                    reply = self.send(file, name="/Users/ann/my files/list.json")
                    self.assertEqual(reply.status_code, 422, reply.text)
                    detail = reply.json()["detail"]
                    self.assertTrue(detail.startswith("list.json: "), detail)
                    if what in ("empty", "not json", "not text", "deep", "nul", "infinite"):
                        self.assertNotIn("char ", detail)
                    for word in ("my files", "jane@", "passwd", "the app", "Traceback"):
                        self.assertNotIn(word, detail)
        self.assertEqual(self.count(), 0)

    def test_a_copy_whose_id_would_be_too_long(self):
        name = "d" * 80
        self.add(definition(name))
        file = definition(name, editions=("2026",))
        shown = self.look(file)
        self.assertEqual(self.send(file, choice="keep_both", stamp=shown["stamp"]).status_code, 422)
        self.assertEqual(self.bring(file, "replace")["version"], 2)

    def test_too_big_and_signed_out(self):
        reply = self.send(b" " * (awards.MAX_FILE_BYTES + 1))
        self.assertEqual((reply.status_code, reply.json()["detail"]), (413, "That file is too big to be an award."))
        self.page.cookies.clear()
        self.assertEqual({self.send(b"x" * 100_000).status_code, self.page.get("/api/awards/demo/versions").status_code, self.page.get("/api/awards/bookfest/file").status_code,
                          self.remove("demo", 1).status_code, self.restore("demo", 1, 1).status_code}, {401})


class TestHistory(ShelfBase):
    def test_who_changed_what_and_going_back(self):
        self.add(definition(), user=self.ben)
        self.bring(definition(editions=("2026",), name="Demo Prize"), "replace")
        past = self.past()
        self.assertEqual([(v["version"], v["change"], v["by"], v["you"], v["name"], v["editions"], v["current"]) for v in past["versions"]],
                         [(2, "imported", "Ann", True, "Demo Prize", 1, True), (1, "added", "Ben", False, "Demo Awards", 2, False)])
        self.assertEqual([v["you"] for v in self.past(page=self.other)["versions"]], [False, True])
        self.assertEqual(self.restore("demo", 2, 2).status_code, 422)
        back = self.restore("demo", 2, 1).json()
        self.assertEqual((back["name"], back["version"], len(back["editions"])), ("Demo Awards", 3, 2))
        self.assertEqual(self.past()["versions"][0]["change"], "restored")
        self.assertEqual(self.count(), 3)
        for to in (9, 0):
            self.assertEqual(self.restore("demo", 3, to).status_code, 422, to)

    def test_only_a_name_leaves(self):
        self.add(definition(), user=self.ben)
        self.add(definition("other"), user=self.ben)
        self.remove("other", 1, self.other)
        said = json.dumps([self.past(), self.page.get("/api/awards").json(), self.look(definition(editions=("2026",)))])
        self.assertNotIn(str(self.ben), said)
        self.assertNotIn("@", said)
        with self.owner() as conn:
            conn.execute("UPDATE app.users SET name = NULL WHERE id = %s", (self.ben,))
        self.assertIsNone(self.past()["versions"][0]["by"])
        self.assertEqual(self.rows(self.ann, "SELECT count(*) AS n FROM app.users")[0]["n"], 1)

    def test_an_untouched_built_in_and_one_that_never_was(self):
        self.assertEqual(self.past("bookfest"), {"id": "bookfest", "version": 0, "built_in": True, "versions": []})
        self.assertEqual({self.page.get("/api/awards/nothing/versions").status_code, self.restore("nothing", 0, 1).status_code, self.remove("nothing", 0).status_code}, {404})
        self.assertEqual(self.restore("bookfest", 0, 0).status_code, 422)

    def test_a_version_that_no_longer_loads(self):
        with self.store.as_user(self.ann) as conn:
            conn.execute("SELECT app.save_award('demo', 0, %s, 'added')", (json.dumps({"id": "demo", "name": 7}),))
        self.assertEqual([p["id"] for p in self.page.get("/api/awards").json()["problems"]], ["demo"])
        self.assertEqual([v["usable"] for v in self.past()["versions"]], [False])
        self.assertEqual(self.bring(definition(), "replace")["version"], 2)
        self.assertEqual(self.restore("demo", 2, 1).status_code, 422)
        self.assertEqual(self.remove("demo", 2).status_code, 200)

    def test_changed_since_it_was_looked_at(self):
        self.add(definition())
        self.add(definition(editions=("2026",)), user=self.ben, change="edited")
        for reply in (self.restore("demo", 1, 1), self.remove("demo", 1)):
            self.assertEqual((reply.status_code, reply.json()["award"]["version"]), (409, 2))
        self.assertEqual(self.count(), 2)


class TestRemoved(ShelfBase):
    def test_it_goes_for_everyone_and_what_was_collected_stays(self):
        self.add(definition(), {"2024": ["a.test", "b.test"], "2025": ["c.test"]})
        job = self.collect("demo")["job"]["id"]
        self.collect("demo", page=self.other)
        gone = self.remove("demo", 1, self.other).json()["removed"]
        self.assertEqual((gone["id"], gone["name"], gone["version"], gone["restore"], gone["you"]), ("demo", "Demo Awards", 2, 1, True))
        self.assertNotIn("demo", self.ids())
        self.assertEqual([(g["by"], g["you"]) for g in self.gone()], [("Ben", False)])
        self.assertEqual(self.outcome(job)["websites"], 3)
        self.assertEqual([c["job"] for c in self.page.get("/api/awards/demo/collections").json()["collections"]], [job])
        for body in ({"job": job}, {"job": job, "award": "demo"}):
            review = self.page.post("/api/awards/review", json=body)
            self.assertEqual((review.status_code, review.json()["total"]), (201, 3), review.text)
            self.assertEqual(review.json()["file_name"], "Demo Awards: Year 2024, Year 2025")
        self.assertIn("https://c.test/", self.page.get(f"/api/reviews/{review.json()['id']}/websites.csv").text)
        self.assertEqual(self.page.get("/api/awards/demo/file").status_code, 404)
        back = self.restore("demo", 2, 1).json()
        self.assertEqual((back["version"], back["saved"]["sites"]), (3, 3))
        self.assertEqual(self.gone(), [])

    def test_whoever_still_has_it_on_screen_is_told(self):
        self.add(definition())
        self.remove("demo", 1)
        chosen = {"id": "demo", "version": 1, "mode": "all", "editions": []}
        for reply in (self.other.post("/api/awards/collect", json={"awards": [chosen], "sample": False}, headers={"Idempotency-Key": "k" * 16}),
                      self.other.post("/api/awards/demo/start-pages", json={"version": 1, "text": "https://demo.awards.test/x"}),
                      self.other.post("/api/awards/review", json={"awards": [{"id": "demo"}]}), self.remove("demo", 1, self.other), self.remove("demo", 2, self.other)):
            self.assertEqual((reply.status_code, reply.json()["award"]), (409, None), reply.text)
        self.assertEqual(self.containers.launched, [])

    def test_a_job_that_is_going_finishes(self):
        self.add(definition(), {"2024": ["a.test"], "2025": ["b.test"]})
        job = self.ask("demo").json()["id"]
        self.assertEqual(self.remove("demo", 1, self.other).status_code, 200)
        self.play()
        self.assertEqual(self.states(self.outcome(job)), {"2024": ("complete", 1), "2025": ("complete", 1)})
