"""The shared award library and collecting, against a real Postgres: the real routes, the real collect
container over made-up award sites, and what a container that lies is allowed to say. No network, no
browser. Skipped without TEST_DATABASE_URL."""

import asyncio
import csv as csvlib
import io
import json
import random
import tempfile
import time
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from author_crawler import awards, collect, db, ingest  # noqa: E402
from author_crawler.scrapers import engine, fetch  # noqa: E402
from author_crawler.scrapers.fetch import FetchError  # noqa: E402
from author_crawler.utils import page_key  # noqa: E402
from author_crawler.web import api, jobs, library, worker  # noqa: E402
from tests.fakes import FakeFetcher  # noqa: E402
from tests.unit.test_web_jobs import JobsBase, TestRoutes  # noqa: E402

BASE = "https://crawler.example"
DENIED = (psycopg.errors.InsufficientPrivilege, psycopg.errors.RaiseException)


def definition(award_id="demo", editions=("2024", "2025"), name=None, fetcher="requests", site=None, **more):
    site = site or f"https://{award_id.replace('_', '-')}.awards.test"
    return {"format": "author-crawler-award", "version": 1, "id": award_id, "name": name or f"{award_id.title()} Awards", "site": site,
            "editions": [{"key": k, "label": f"Year {k}", "urls": [f"{site}/{k}"]} for k in editions],
            "recipe": {"name": award_id, "site": site, "fetcher": fetcher, "concurrency": 3, "seeds": {"urls": [f"{site}/{k}" for k in editions]},
                       "layers": [{"follow": {"type": "url", "url_regex": "/book/"}}],
                       "extract": {"per_page": "one", "rule": {"type": "link_text", "text": "website"}}}, **more}


def pages_for(award, books):
    """books: {edition: [author host, None (no link) or 404 (missing page), ...]}."""
    site, pages = award["site"], {}
    for edition, found in books.items():
        items = []
        for i, author in enumerate(found):
            url = f"{site}/book/{edition}-{i}"
            items.append(f'<a href="{url}">Book {i}</a>')
            if author != 404:
                link = f'<a href="https://{author}/">website</a>' if author else ""
                pages[url] = f"<html><title>Book</title><p>{'A novel about a garden. ' * 5}</p>{link}</html>"
        pages[f"{site}/{edition}"] = f"<html><title>Winners</title><p>{'The winners of the year. ' * 5}</p>{''.join(items)}</html>"
    return pages


class CollectBase(JobsBase):
    def setUp(self):
        super().setUp()
        self.jobs = jobs.Jobs(self.store, self.containers, self.alarm, secret="s" * 40)
        self.page, self.other = TestRoutes.client(self, self.ann), TestRoutes.client(self, self.ben)
        with self.owner() as conn:      # shared, so nobody's deletion takes it away
            conn.execute("ALTER TABLE app.award_versions NO FORCE ROW LEVEL SECURITY")
            conn.execute("DELETE FROM app.award_versions")
            conn.execute("ALTER TABLE app.award_versions FORCE ROW LEVEL SECURITY")
        self.web, self.ran = FakeFetcher(), 0
        self.made = []
        for module in (engine, fetch):
            p = patch.object(module, "make_fetcher", side_effect=self.fetcher)
            p.start()
            self.addCleanup(p.stop)

    def fetcher(self, kind, concurrency, delay):
        self.made.append((kind, concurrency, delay))
        return self.web

    def add(self, award, books=None, user=None, change="added"):
        with self.store.as_user(user or self.ann) as conn, library.opened(conn) as shelf:
            library.save(conn, shelf, awards.load_award(award), change)
        if books:
            self.web.pages.update(pages_for(award, books))
        return award

    def listed(self, award_id="demo", page=None):
        return next(a for a in (page or self.page).get("/api/awards").json()["awards"] if a["id"] == award_id)

    def ask(self, *chosen, page=None, key=None, sample=False):
        """chosen: award ids, or (award id, [editions]) or (award id, "new")."""
        page, body = page or self.page, []
        for one in chosen:
            award, what = one if isinstance(one, tuple) else (one, "all")
            body.append({"id": award, "version": self.listed(award, page)["version"], "mode": what if isinstance(what, str) else "custom",
                         "editions": [] if isinstance(what, str) else what})
        return page.post("/api/awards/collect", json={"awards": body, "sample": sample}, headers={"Idempotency-Key": key or uuid.uuid4().hex})

    def collect(self, *chosen, **options):
        reply = self.ask(*chosen, **options)
        self.assertEqual(reply.status_code, 201, reply.text)
        self.play()
        return self.outcome(reply.json()["id"], options.get("page"))

    def outcome(self, job, page=None):
        reply = (page or self.page).get(f"/api/collections/{job}")
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    # ── Containers ──

    def app(self):
        return api.create_app(store=self.store, google=None, keys=None, cookie_secret="c" * 40, base_url=BASE, jobs=self.jobs)

    def play(self, limit=40, count=None, **options):
        """Run the launched containers, one after the other: the real worker against the real routes."""
        codes = []
        while self.ran < len(self.containers.launched) and count != 0:
            self.assertLess(self.ran, limit)
            kind, attempt, token, _ = self.containers.launched[self.ran]
            self.assertEqual(kind, "crawl")
            self.ran += 1
            codes.append(asyncio.run(asyncio.wait_for(self.container_main(attempt, token, **options), 60)))
            count = None if count is None else count - 1
        return codes

    async def container_main(self, attempt, token, **options):
        c = worker.JobCoordinator(BASE, str(attempt), token, transport=httpx.ASGITransport(self.app()), retry_for=2)
        try:
            return await worker.run_job(c, flush_every=0.01, **options)
        finally:
            await c.aclose()

    def hand(self, n=-1):
        """The latest container, played by hand: call(name, **body) -> reply."""
        _, attempt, token, _ = self.containers.launched[n]
        self.ran = len(self.containers.launched)
        client = TestClient(self.app(), base_url=BASE)

        def call(name, **body):
            return client.post(f"/internal/work/{attempt}/{name}", json=body, headers={"Authorization": f"Bearer {token}"})
        claim = call("claim").json()

        def held(name, **body):
            return call(name, **{"generation": claim["generation"], **body})
        return claim, held

    def states(self, outcome):
        return {e["key"]: (e["state"], e["sites"]) for a in outcome["awards"] for e in a["editions"]}


GOOD = {"pages_read": 1, "failed_pages": 0, "refused_pages": 0, "limited": False}


class TestLibrary(CollectBase):
    def test_the_six_built_ins_and_a_shared_one(self):
        before = self.page.get("/api/awards").json()
        self.assertEqual({a["id"] for a in before["awards"]}, {a.id for a in awards.builtin_awards()})
        self.assertEqual({(a["origin"], a["version"]) for a in before["awards"]}, {("built in", 0)})
        self.assertEqual({a["id"] for a in before["awards"] if a["needs_start_pages"]}, {"ibpa", "naiwe"})
        self.add(definition())
        for page in (self.page, self.other):
            mine = self.listed(page=page)
            self.assertEqual((mine["name"], mine["origin"], mine["version"], [e["label"] for e in mine["editions"]]), ("Demo Awards", "added", 1, ["Year 2024", "Year 2025"]))

    def test_what_someone_collected_stays_theirs(self):
        self.add(definition(), {"2024": ["a.test", "b.test"], "2025": ["c.test"]})
        done = self.collect("demo")
        self.assertEqual(self.listed()["saved"]["sites"], 3)
        theirs = self.listed(page=self.other)
        self.assertIsNone(theirs["saved"])
        self.assertTrue(all(e["complete"] is None and e["attempt"] is None for e in theirs["editions"]))
        self.assertEqual(self.other.get("/api/awards/demo/collections").json(), {"collections": []})
        job = done["job"]["id"]
        for reply in (self.other.get(f"/api/collections/{job}"), self.other.post("/api/awards/review", json={"job": job}), self.other.post(f"/api/jobs/{job}/stop"),
                      self.other.get(f"/api/collections/{uuid.uuid4()}"), self.other.get("/api/collections/7")):
            self.assertEqual((reply.status_code, reply.json()), (404, {"detail": "not found"}))
        self.assertEqual(self.other.get("/api/jobs").json(), {"jobs": []})
        self.assertEqual(self.other.post("/api/awards/review", json={"awards": [{"id": "demo", "editions": None}]}).status_code, 409)
        everything = json.dumps([self.other.get(p).json() for p in ("/api/awards", "/api/jobs", "/api/reviews", "/api/runs")])
        self.assertNotIn("a.test", everything)

    def test_versions_are_only_ever_added(self):
        self.add(definition())
        with self.store.as_user(self.ben) as conn:
            for expected, saved in ((0, None), (5, None), (1, 2)):
                self.assertEqual(conn.execute("SELECT app.save_award('demo', %s, %s, 'edited') AS v", (expected, json.dumps(definition(name="Renamed")))).fetchone()["v"], saved)
        for sql in ("UPDATE app.award_versions SET change = 'edited'", "DELETE FROM app.award_versions",
                    "INSERT INTO app.award_versions (award_id, version, definition, change) VALUES ('x', 1, '{}', 'added')"):
            with self.subTest(sql), self.assertRaises(DENIED), self.store.as_user(self.ann) as conn:
                conn.execute(sql)
        rows = self.rows(self.cat, "SELECT version, changed_by FROM app.award_versions ORDER BY version")
        self.assertEqual([(r["version"], r["changed_by"]) for r in rows], [(1, self.ann), (2, self.ben)])
        self.assertEqual(self.listed()["name"], "Renamed")

    def test_nobody_signed_in_sees_and_saves_nothing(self):
        self.add(definition())
        with self.store.as_service() as conn:
            self.assertEqual(conn.execute("SELECT count(*) AS n FROM app.award_versions").fetchone()["n"], 0)
        with self.assertRaises(psycopg.Error), self.store.as_service() as conn:
            self.assertIsNone(conn.execute("SELECT app.save_award('demo', 1, '{}', 'edited') AS v").fetchone()["v"])
            raise psycopg.Error("nothing saved, which is as good")
        self.page.cookies.clear()
        for method, path in (("GET", "/api/awards"), ("POST", "/api/awards/collect"), ("POST", "/api/awards/review"), ("POST", "/api/awards/demo/start-pages"),
                             ("GET", "/api/awards/demo/collections"), ("GET", f"/api/collections/{uuid.uuid4()}"), ("GET", f"/api/reviews/{uuid.uuid4()}/websites.csv")):
            self.assertEqual(self.page.request(method, path, json={} if method == "POST" else None).status_code, 401, path)

    def test_a_removed_award_is_gone_and_a_removed_copy_shows_the_built_in(self):
        self.add(definition())
        self.add(definition("naiwe", ("p1",), site="https://news.naiwe.org"))
        self.assertEqual(self.listed("naiwe")["origin"], "copy")
        with self.store.as_user(self.ann) as conn:
            for award in ("demo", "naiwe"):
                self.assertEqual(conn.execute("SELECT app.save_award(%s, 1, NULL, 'removed') AS v", (award,)).fetchone()["v"], 2)
        self.assertEqual((self.listed("naiwe")["origin"], self.listed("naiwe")["version"]), ("built in", 2))
        self.assertNotIn("demo", {a["id"] for a in self.page.get("/api/awards").json()["awards"]})

    def test_one_that_cannot_be_read_does_not_hide_the_others(self):
        self.add(definition())
        with self.store.as_user(self.ann) as conn:
            conn.execute("SELECT app.save_award('broken', 0, %s, 'added')", (json.dumps({"format": "author-crawler-award", "version": 9}),))
        found = self.page.get("/api/awards").json()
        self.assertIn("demo", {a["id"] for a in found["awards"]})
        self.assertEqual([p["id"] for p in found["problems"]], ["broken"])

    def test_private_text_is_never_shared(self):
        private = definition(name="Awards by me@gmail.com")
        with self.assertRaises(awards.AwardError):
            self.add(private)
        self.assertEqual(self.rows(self.ann, "SELECT 1 FROM app.award_versions"), [])

    def test_start_pages_are_for_everyone(self):
        def post(version, text, page=None):
            return (page or self.page).post("/api/awards/ibpa/start-pages", json={"version": version, "text": text})
        bad = post(0, "https://ibpabookaward.org/winners\nhttps://elsewhere.test/x")
        self.assertEqual(bad.status_code, 422)
        self.assertIn("Line 2", bad.json()["detail"])
        self.assertEqual(self.listed("ibpa")["version"], 0)
        good = post(0, "https://ibpabookaward.org/winners")
        self.assertEqual((good.status_code, good.json()["needs_start_pages"], good.json()["version"]), (200, False, 1), good.text)
        late = post(0, "https://ibpabookaward.org/other", self.other)
        self.assertEqual((late.status_code, late.json()["award"]["version"]), (409, 1))
        self.assertEqual(len(post(1, "https://ibpabookaward.org/other", self.other).json()["editions"]), 2)
        self.assertEqual(self.page.post("/api/awards/none/start-pages", json={"version": 0, "text": "https://x.test"}).status_code, 404)


class TestSameAsTheDesktop(CollectBase):
    def on_the_desktop(self, definitions, wanted):
        """The desktop's own collector, on its own database. {(award, edition): (state, sites, error, pairs)}, plan."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(db, "DB_PATH", Path(tmp) / "x.db"), awards.using(Path(tmp) / "awards"):
            db.init_db()
            for d in definitions:
                a = awards.load_award(d)
                awards.save_award(a, Path(tmp) / "awards" / f"{a.id}.award.json")
            shelf = {a.id: a for a in awards.library().awards}

            class Here(collect.Collector):      # its thread doesn't inherit awards.using
                def _launch(self, plan, sample):
                    self._state = dict(self._blank(), awards=[{"award_id": a.id, "state": "", "editions": [{"key": e.key} for e in es]} for a, es in plan])
                    asyncio.run(self._execute(plan, sample, uuid.uuid4().hex))
            Here().start_many([(shelf[a], keys) for a, keys in wanted])
            with db.get_conn() as conn:
                rows = conn.execute("SELECT * FROM collections ORDER BY id").fetchall()
                found = {(r["award_id"], r["edition_key"]): (r["state"], r["sites"], r["error"], [tuple(p) for p in conn.execute(
                    "SELECT url, source_url FROM collection_sites WHERE collection_id = ? ORDER BY position", (r["id"],))]) for r in rows}
            ids = [r["id"] for r in rows if r["state"] in ("complete", "partial")]
            plan = ingest.plan_from_collections(ids) if ids else None
            return found, plan

    def test_random_awards_collected_both_ways(self):
        seen = set()
        for seed in range(12):
            rng = random.Random(seed)
            with self.subTest(seed=seed):
                if seed:
                    self.setUp()
                definitions, wanted = [], []
                pool = [f"writer{i}.test" for i in range(14)] + ["www.writer1.test", "facebook.com/me"]
                for n in range(rng.randint(1, 3)):
                    keys = [str(2020 + k) for k in range(rng.randint(1, 4))]
                    d = definition(f"award{seed}_{n}", keys)
                    self.add(d, {k: [rng.choice([*rng.sample(pool, 3), None, 404] if rng.random() < .5 else pool) for _ in range(rng.randint(0, 6))] for k in keys})
                    if rng.random() < .2:
                        self.web.pages.pop(f"{d['site']}/{keys[0]}")
                    definitions.append(d)
                    wanted.append((d["id"], sorted(rng.sample(keys, rng.randint(1, len(keys))))))
                theirs, plan = self.on_the_desktop(definitions, wanted)
                done = self.collect(*wanted)
                rows = self.rows(self.ann, "SELECT * FROM app.collections ORDER BY position")
                ours = {(r["award_id"], r["edition_key"]): (r["state"], r["sites"], r["error"], [(p["url"], p["source_url"]) for p in self.rows(
                    self.ann, "SELECT url, source_url FROM app.collection_sites WHERE collection_id = %s ORDER BY position", r["id"])]) for r in rows}
                self.assertEqual(ours, theirs)
                self.assertEqual(done["job"]["state"], "done")
                seen |= {v[0] for v in ours.values()}
                review = self.page.post("/api/awards/review", json={"job": done["job"]["id"]})
                if plan is None:
                    self.assertEqual(review.status_code, 409)
                    continue
                self.assertEqual(review.status_code, 201, review.text)
                stored = self.rows(self.ann, "SELECT plan FROM app.reviews")[0]["plan"]
                self.assertEqual((stored["file_name"], stored["repeated"], stored["blocked"]), (plan.file_name, plan.repeated, plan.blocked))
                self.assertEqual([(s["url"], [tuple(p) for p in s["sources"]], [tuple(a) for a in s["awards"]]) for s in stored["sites"]],
                                 [(s.url, s.sources, s.awards) for s in plan.sites])
                self.assertEqual(done["websites"], len({page_key(u) for v in theirs.values() for u, _ in v[3]}))
        self.assertEqual(seen, {"complete", "partial", "failed"})


class TestCollecting(CollectBase):
    def test_mixed_outcome_and_counts_with_their_scope(self):
        """The owner's example: 5 complete, 2 partial, 3 failed; unique websites, not the sum of the editions."""
        many = {f"c{i}": [f"w{i}-{n}.test" for n in range(4)] + ["shared.test"] for i in range(5)}
        many |= {f"p{i}": [f"q{i}.test", 404] for i in range(2)} | {f"f{i}": [None] if i else [] for i in range(3)}
        self.add(definition("demo", tuple(many)), many)
        done = self.collect("demo")
        self.assertEqual({k: done["counts"][k] for k in ("complete", "partial", "failed")}, {"complete": 5, "partial": 2, "failed": 3})
        self.assertEqual(done["websites"], 5 * 4 + 1 + 2)
        listed = self.listed()
        self.assertEqual((listed["saved"]["sites"], listed["saved"]["editions"]), (23, 7))
        by_key = {e["key"]: e for e in listed["editions"]}
        self.assertEqual((by_key["c0"]["complete"]["sites"], by_key["p0"]["complete"], by_key["p0"]["attempt"]["state"], by_key["p0"]["attempt"]["failed_pages"]), (5, None, "partial", 1))
        job = done["job"]
        self.assertEqual((job["kind"], job["title"], job["cost"], job["run_id"], job["websites"]), ("collect", "Demo Awards", 0, None, 23))
        self.assertEqual(job["editions"], {"done": 10, "total": 10, "complete": 5, "partial": 2, "failed": 3, "stopped": 0})
        self.assertFalse([k for k in json.dumps(done).split('"') if k == "collection_id"])

    def test_no_key_is_needed_and_a_double_click_is_one_job(self):
        self.add(definition(), {"2024": ["a.test"], "2025": ["b.test"]})
        with self.store.as_user(self.ann) as conn:
            conn.execute("DELETE FROM app.key_refs")
        first, second = self.ask("demo", key="click-0001"), self.ask("demo", key="click-0001")
        self.assertEqual((first.status_code, second.status_code, first.json()["id"]), (201, 201, second.json()["id"]))
        self.assertTrue(first.json()["starting"])
        self.assertEqual(len(self.containers.launched), 1)
        self.assertEqual(self.ask(("demo", ["2025"])).status_code, 409)      # being collected already
        self.play()
        self.assertEqual(self.outcome(first.json()["id"])["job"]["state"], "done")
        self.assertEqual(self.ask(("demo", ["2025"])).status_code, 201)

    def test_only_the_editions_without_a_complete_collection(self):
        self.add(definition(editions=("1", "2", "3", "4")), {"1": ["a.test"], "2": ["b.test", 404], "3": [], "4": ["d.test"]})
        self.collect(("demo", ["1", "2", "3"]))
        done = self.collect(("demo", "new"))
        self.assertEqual(set(self.states(done)), {"2", "3", "4"})
        self.web.pages.update(pages_for(definition(), {"2": ["b.test"], "3": ["c.test"]}))
        self.collect(("demo", "new"))
        nothing = self.ask(("demo", "new"))
        self.assertEqual((nothing.status_code, nothing.json()["detail"]), (409, "Every edition of Demo Awards has been collected. Choose editions to collect one again."))

    def test_what_cannot_be_asked(self):
        self.add(definition())
        for chosen, sample, code in ((("demo", ["1999"]), False, (409, 422)), (("demo", []), False, (409, 422)), ("ibpa", False, (409, 422)), ("nothing", False, (404,))):
            with self.subTest(chosen):
                body = [{"id": chosen[0] if isinstance(chosen, tuple) else chosen, "version": 1 if "demo" in chosen else 0,
                         "mode": "custom" if isinstance(chosen, tuple) else "all", "editions": chosen[1] if isinstance(chosen, tuple) else []}]
                reply = self.page.post("/api/awards/collect", json={"awards": body, "sample": sample}, headers={"Idempotency-Key": uuid.uuid4().hex})
                self.assertIn(reply.status_code, code, reply.text)
        one = {"id": "demo", "version": 1, "mode": "all", "editions": []}
        for body in ({"awards": [one, one], "sample": False}, {"awards": [], "sample": False}, {"awards": [one, {**one, "id": "bookfest", "version": 0}], "sample": True}, {"awards": [one] * 21, "sample": False}):
            self.assertIn(self.page.post("/api/awards/collect", json=body, headers={"Idempotency-Key": uuid.uuid4().hex}).status_code, (409, 422))
        self.assertEqual(self.page.post("/api/awards/collect", json={"awards": [one], "sample": False}).status_code, 422)      # no Idempotency-Key
        with self.store.as_user(self.ben) as conn:
            conn.execute("SELECT app.save_award('demo', 1, %s, 'edited')", (json.dumps(definition(name="Edited")),))
        old = self.page.post("/api/awards/collect", json={"awards": [one], "sample": False}, headers={"Idempotency-Key": uuid.uuid4().hex})
        self.assertEqual((old.status_code, old.json()["award"]["name"]), (409, "Edited"))
        self.assertEqual(self.containers.launched, [])
        self.assertEqual(self.rows(self.ann, "SELECT 1 FROM app.collections"), [])

    def test_a_sample_saves_nothing_and_remembers_the_choice(self):
        books = {str(y): [f"a{y}-{i}.test" for i in range(9)] for y in range(2016, 2025)}
        self.add(definition(editions=tuple(books)), books)
        done = self.collect("demo", sample=True)
        self.assertTrue(done["sample"] and done["job"]["sample"])
        self.assertEqual(len(done["pairs"]), 5)
        self.assertEqual(done["chosen"][0]["id"], "demo")
        self.assertEqual(len(done["awards"][0]["editions"]), 1)
        self.assertIsNone(self.listed()["saved"])
        self.assertTrue(all(e["attempt"] is None and e["complete"] is None for e in self.listed()["editions"]))
        self.assertEqual(self.page.post("/api/awards/review", json={"job": done["job"]["id"]}).status_code, 409)
        self.assertEqual(self.states(self.collect(("demo", "new"))).keys(), books.keys())

    def test_at_most_twenty_starts_an_hour(self):
        self.add(definition(editions=tuple(str(n) for n in range(25))), {str(n): [f"a{n}.test"] for n in range(25)})
        codes = [self.ask(("demo", [str(n)])).status_code for n in range(21)]
        self.assertEqual(codes, [201] * 20 + [409])
        self.assertEqual(self.ask("bookfest", page=self.other).status_code, 201)

    def test_a_search_and_a_collection_share_the_two_places(self):
        self.add(definition(), {"2024": ["a.test"], "2025": ["b.test"]})
        search = self.start(self.ann, "x")
        gathering = self.ask("demo").json()
        third = self.ask("demo", page=self.other).json()
        self.assertEqual((search["state"], gathering["state"], third["state"], third["position"]), ("running", "running", "queued", 1))
        self.assertEqual([j["kind"] for j in self.page.get("/api/jobs?active=true").json()["jobs"]], ["collect", "search"])
        self.settle_mixed()
        self.assertEqual(self.state(self.ann, search)["state"], "done")
        self.assertEqual(self.outcome(gathering["id"])["websites"], 2)
        self.assertEqual(self.outcome(third["id"], self.other)["websites"], 2)
        self.clean()

    def settle_mixed(self):
        while self.ran < len(self.containers.launched):
            kind, attempt, token, _ = self.containers.launched[self.ran]
            with self.owner() as conn:
                conn.execute("ALTER TABLE app.attempts NO FORCE ROW LEVEL SECURITY")
                phase = conn.execute("SELECT phase FROM app.attempts WHERE id = %s", (attempt,)).fetchone()[0]
                conn.execute("ALTER TABLE app.attempts FORCE ROW LEVEL SECURITY")
            if phase == "collect":
                self.play(count=1)
            else:
                self.ran += 1
                self.container(kind, attempt, token)


class TestTheOrderOfThings(CollectBase):
    """Edition names and page addresses follow the order in which a recipe names its variables."""

    def test_the_bookfest_keeps_its_edition_names(self):
        site = "https://www.thebookfest.com"
        start = f"{site}/pavillion/books-fall-2024/"
        self.web.pages = {start: f'<p>{"Winners of the season. " * 5}</p><a href="{site}/book/one/"><img src="x.png"></a>',
                          f"{site}/book/one/": "<p>A book.</p>"}
        keys = [e["key"] for e in self.listed("bookfest")["editions"]]
        self.assertEqual(keys[:2], ["spring-2026", "fall-2026"])
        done = self.collect(("bookfest", ["fall-2024"]))
        self.assertEqual(done["awards"][0]["editions"][0]["label"], "Fall 2024")
        self.assertIn(start, self.web.fetched)
        self.assertEqual(done["job"]["state"], "done")

    def test_a_shared_copy_is_stored_as_it_was_written(self):
        for built_in in awards.builtin_awards():
            with self.subTest(built_in.id):
                with self.store.as_user(self.ann) as conn, library.opened(conn) as shelf:
                    library.save(conn, shelf, built_in, "edited")
                with self.store.as_user(self.ben) as conn, library.opened(conn) as shelf:
                    copy = shelf.award(built_in.id)
                self.assertEqual([(e.key, e.label, e.urls) for e in copy.editions], [(e.key, e.label, e.urls) for e in built_in.editions])
                self.assertEqual(json.dumps(awards.award_to_dict(copy)), json.dumps(awards.award_to_dict(built_in)))

    def test_choices_with_odd_characters(self):
        self.add(definition(), {"2024": ["a.test"], "2025": ["b.test"]})
        body = {"awards": [{"id": "demo", "version": 1, "mode": "all", "editions": ["\x00", "x" * 5000]}], "sample": False}
        reply = self.page.post("/api/awards/collect", json=body, headers={"Idempotency-Key": uuid.uuid4().hex})
        self.assertIn(reply.status_code, (201, 422))

    def test_a_large_report_does_not_hold_up_everyone(self):
        self.add(definition(), {})
        self.ask("demo")
        _, call = self.hand()
        call("begin", n=0)
        pairs = [[f"https://writer{i}.test/a/long/enough/path", f"https://demo.awards.test/book/{i}"] for i in range(60_000)]
        locked, real = [], self.jobs.as_attempt

        @contextmanager
        def timed(*args):
            with real(*args) as conn:
                began = time.monotonic()
                yield conn
            locked.append(time.monotonic() - began)
        with patch.object(self.jobs, "as_attempt", timed):
            self.assertEqual(call("collected", n=0, pairs=pairs, **GOOD).status_code, 200)
        self.assertEqual(self.rows(self.ann, "SELECT count(*) AS n FROM app.collection_sites")[0]["n"], 20_000)
        self.assertLess(max(locked), 2.0)


class TestInterrupted(CollectBase):
    def test_a_dead_container_repeats_only_its_own_edition(self):
        self.add(definition(editions=("1", "2", "3")), {"1": ["a.test"], "2": ["b.test"], "3": ["c.test"]})
        job = self.ask("demo").json()["id"]
        claim, call = self.hand()
        given = call("editions").json()["editions"]
        self.assertEqual([e["urls"] for e in given], [[f"https://demo.awards.test/{k}"] for k in "123"])
        self.assertEqual(call("begin", n=0).status_code, 200)
        self.assertEqual(call("collected", n=0, pairs=[["https://a.test/", "https://demo.awards.test/book/1-0"]], **GOOD).status_code, 200)
        call("begin", n=1)
        call("heartbeat", done=7)
        now = self.outcome(job)
        self.assertEqual((self.states(now)["1"], now["job"]["editions"]["done"], now["job"]["current"]), (("complete", 1), 1, {"award": "Demo Awards", "label": "Year 2", "pages": 7}))
        self.expire()
        self.jobs.sweep()
        self.assertEqual(call("collected", n=1, pairs=[["https://late.test/", "https://demo.awards.test/x"]], **GOOD).status_code, 409)      # too late
        self.play()
        self.assertEqual(self.states(self.outcome(job)), {"1": ("complete", 1), "2": ("complete", 1), "3": ("complete", 1)})
        self.assertNotIn("https://demo.awards.test/1", self.web.fetched)
        self.assertEqual(self.outcome(job)["job"]["state"], "done")

    def test_an_edition_that_keeps_killing_the_container_is_given_up_and_the_rest_goes_on(self):
        self.add(definition(editions=("1", "2")), {"1": ["a.test"], "2": ["b.test"]})
        job = self.ask("demo").json()["id"]
        for _ in range(3):
            _, call = self.hand()
            self.assertEqual(call("begin", n=0).status_code, 200)
            self.expire()
            self.jobs.sweep()
        self.play()
        done = self.outcome(job)
        self.assertEqual(self.states(done), {"1": ("failed", 0), "2": ("complete", 1)})
        self.assertIn("three times", done["awards"][0]["editions"][0]["error"])
        self.assertEqual(done["job"]["state"], "done")

    def test_stopping_keeps_what_is_finished(self):
        self.add(definition(editions=("1", "2", "3")), {"1": ["a.test"], "2": ["b.test"], "3": ["c.test"]})
        job = self.ask("demo").json()["id"]

        class Slow(FakeFetcher):
            async def fetch(inner, url):
                if url.endswith("/2"):
                    self.jobs.stop(self.ann, uuid.UUID(job))
                    await asyncio.sleep(30)
                return await FakeFetcher.fetch(inner, url)
        self.web = Slow(self.web.pages)
        self.play(heartbeat_every=0.05)
        done = self.outcome(job)
        self.assertEqual(self.states(done), {"1": ("complete", 1), "2": ("stopped", done["awards"][0]["editions"][1]["sites"]), "3": ("stopped", done["awards"][0]["editions"][2]["sites"])})
        self.assertEqual([e["started"] for e in done["awards"][0]["editions"]], [True, True, False])
        self.assertEqual((done["job"]["state"], done["websites"]), ("stopped", 1))
        self.assertEqual(self.page.post("/api/awards/review", json={"job": job}).json()["total"], 1)
        self.clean()

    def test_stopped_before_it_started(self):
        self.add(definition())
        job = self.ask("demo").json()["id"]
        self.assertEqual(self.page.post(f"/api/jobs/{job}/stop").json()["state"], "stopped")
        self.assertEqual({s for s, _ in self.states(self.outcome(job)).values()}, {"stopped"})
        self.assertEqual(self.ask("demo").status_code, 201)

    def test_an_award_edited_meanwhile_does_not_change_the_job(self):
        self.add(definition(), {"2024": ["a.test"], "2025": ["b.test"]})
        job = self.ask("demo").json()["id"]
        with self.store.as_user(self.ben) as conn:
            conn.execute("SELECT app.save_award('demo', 1, NULL, 'removed')")
        self.play()
        done = self.outcome(job)
        self.assertEqual((done["websites"], done["awards"][0]["name"], done["awards"][0]["editions"][0]["label"]), (2, "Demo Awards", "Year 2024"))
        self.assertEqual(self.page.post("/api/awards/review", json={"job": job}).status_code, 201)

    def test_deactivating_ends_it(self):
        self.add(definition())
        self.ask("demo")
        with self.owner() as conn:
            conn.execute("UPDATE app.users SET active = false WHERE id = %s", (self.ann,))
        self.assertEqual({r["state"] for r in self.rows(self.ann, "SELECT state FROM app.collections")}, {"stopped"})
        self.assertEqual(self.listed(page=self.other)["id"], "demo")      # the award itself stays


class TestTheContainer(CollectBase):
    def test_limits_keep_what_was_found(self):
        self.add(definition(editions=("1", "2")), {"1": [f"a{i}.test" for i in range(9)], "2": ["b.test"]})
        with patch("author_crawler.web.internal.EDITION_PAGES", 5, create=True):
            done = self.collect("demo")
        first, second = done["awards"][0]["editions"]
        self.assertEqual((first["state"], first["sites"], first["limited"]), ("partial", 4, True))
        self.assertIn("limit", first["error"])
        self.assertEqual((second["state"], second["limited"]), ("complete", False))

    def test_a_site_that_refuses_says_so(self):
        wall = "<html><title>Robot Challenge Screen</title><body>Checking the site connection security. This process is automatic.</body></html>"
        self.add(definition(editions=("1", "2")), {"2": ["b.test", "c.test"]})
        self.web.pages["https://demo.awards.test/1"] = wall
        self.web.errors["https://demo.awards.test/book/2-0"] = FetchError("HTTP 403", status=403)
        first, second = self.collect("demo")["awards"][0]["editions"]
        self.assertEqual((first["state"], first["refused_pages"]), ("failed", 1))
        self.assertIn("refused", first["error"])
        self.assertEqual((second["state"], second["refused_pages"], second["failed_pages"], second["sites"]), ("partial", 1, 1, 1))

    def test_polite_to_the_award_site(self):
        greedy = definition()
        greedy["recipe"]["concurrency"] = 20
        self.add(greedy, {"2024": ["a.test"], "2025": ["b.test"]})
        self.collect("demo")
        self.assertTrue(self.made and all(c <= 4 for _, c, _ in self.made), self.made)

    def test_a_browser_that_cannot_start_is_not_an_empty_award(self):
        self.add(definition(), {"2024": ["a.test"], "2025": ["b.test"]})
        job = self.ask("demo").json()["id"]

        class Dead(FakeFetcher):
            async def __aenter__(self):
                raise FetchError("could not start the browser (gone); run crawl4ai-setup")
        good, self.web = self.web, Dead()
        self.play(count=1)
        self.assertNotIn("failed", {s for s, _ in self.states(self.outcome(job)).values()})
        self.web = good

    def test_one_broken_edition_does_not_end_the_rest(self):
        self.add(definition(), {"2024": ["a.test"], "2025": ["b.test"]})

        class Odd(FakeFetcher):
            async def fetch(self, url):
                if url.endswith("/2024"):
                    raise RuntimeError("a bug")
                return await super().fetch(url)
        self.web = Odd(self.web.pages)
        self.assertEqual({k: v[0] for k, v in self.states(self.collect("demo")).items()}, {"2024": "failed", "2025": "complete"})

    def test_what_a_lying_container_may_say(self):
        self.add(definition(), {})
        job = self.ask("demo").json()["id"]
        other = self.ask("demo", page=self.other).json()["id"]
        claim, call = self.hand(0)
        self.assertEqual(claim["phase"], "collect")
        self.assertIsNone(claim.get("key_version"))
        source = "https://demo.awards.test/x"
        self.assertIn(call("collected", n=0, pairs=[["https://a.test/", source]], **GOOD).status_code, (409, 422))      # not begun
        call("begin", n=0)
        for n in (2, 99, -1):
            self.assertIn(call("begin", n=n).status_code, (409, 422), n)
            self.assertIn(call("collected", n=n, pairs=[], **GOOD).status_code, (409, 422), n)
        for body in ({"pairs": "x"}, {"pairs": [["https://a.test/"]]}, {"pairs": [["https://a.test/", source, "more"]]}, {"pairs": [], "pages_read": -1}, {"pairs": [], "state": "complete"}, {"pairs": [], "failed_pages": 10**12}):
            self.assertEqual(call("collected", n=0, **{**GOOD, **body}).status_code, 422, body)
        for name, body in (("sites", {}), ("results", {"results": []}), ("sending", {"sites": [{"n": 0, "tries": 1}]})):
            self.assertIn(call(name, **body).status_code, (409, 422), name)
        lies = [["https://good.test/", source], ["javascript:alert(1)", source], ["https://good2.test/", "https://elsewhere.test/"], ["https://demo.awards.test/inside", source],
                ["https://" + "a" * 3000 + ".test/", source], ["ftp://a.test/", source], ["https://[bad", source], ["https://nul\x00.test/", source]]
        self.assertEqual(call("collected", n=0, pairs=lies, **GOOD).status_code, 200)
        self.assertEqual([r["url"] for r in self.rows(self.ann, "SELECT url FROM app.collection_sites")], ["https://good.test/"])
        self.assertEqual(call("collected", n=0, pairs=[["https://changed.test/", source]], **GOOD).status_code, 200)      # again: changes nothing
        self.assertEqual([r["url"] for r in self.rows(self.ann, "SELECT url FROM app.collection_sites")], ["https://good.test/"])
        self.assertEqual(self.outcome(other, self.other)["websites"], 0)
        self.assertEqual(self.outcome(job)["websites"], 1)

    def test_a_crawl_container_cannot_use_the_collect_calls(self):
        self.start(self.ann, "x")
        _, call = self.hand()
        for name, body in (("editions", {}), ("begin", {"n": 0}), ("collected", {"n": 0, "pairs": [], **GOOD})):
            self.assertIn(call(name, **body).status_code, (409, 422), name)


class TestReview(CollectBase):
    def ready(self):
        self.add(definition(), {"2024": ["a.test", "b.test"], "2025": ["b.test", "c.test", 404]})
        self.add(definition("second", ("x+y",), name="A + B <b>Awards</b>"), {"x+y": ["c.test", "d.test"]})
        return self.collect("demo", "second")

    def test_awards_and_editions_stay_apart(self):
        done = self.ready()
        review = self.page.post("/api/awards/review", json={"job": done["job"]["id"]}).json()
        self.assertEqual((review["total"], review["repeated"], review["counts"]["new"]), (4, 2, 4))
        self.assertEqual([(a["name"], [(e["label"], e["state"], e["sites"], e["failed_pages"]) for e in a["editions"]]) for a in review["source"]["awards"]],
                         [("Demo Awards", [("Year 2024", "complete", 2, 0), ("Year 2025", "partial", 2, 1)]), ("A + B <b>Awards</b>", [("Year x+y", "complete", 2, 0)])])
        self.assertEqual(self.page.get(f"/api/reviews/{review['id']}").json(), review)
        one = self.page.post("/api/awards/review", json={"awards": [{"id": "second", "editions": None}]}).json()
        self.assertEqual(one["total"], 2)

    def test_a_new_reuse_age_keeps_the_awards(self):
        """The desktop's bug, on the web: changing the age lost the review of an award."""
        done = self.ready()
        review = self.page.post("/api/awards/review", json={"job": done["job"]["id"]}).json()
        begun = self.page.post(f"/api/reviews/{review['id']}/start", json={"seen": review["stamp"], "refresh": "none"}, headers={"Idempotency-Key": uuid.uuid4().hex})
        self.assertEqual(begun.status_code, 201, begun.text)
        run = begun.json()["run_id"]
        found = self.rows(self.ann, "SELECT s.url, u.award_id, u.edition, u.source_url FROM app.run_sources u JOIN app.sites s ON s.id = u.site_id WHERE u.run_id = %s", run)
        self.assertEqual({(r["award_id"], r["edition"]) for r in found if "b.test" in r["url"]}, {("demo", "2024"), ("demo", "2025")})
        seen, self.ran = len(self.containers.launched) - 1, len(self.containers.launched)
        while seen < len(self.containers.launched):
            self.container(*self.containers.launched[seen][:3])
            seen += 1
        with self.owner() as conn:
            conn.execute("ALTER TABLE app.site_results NO FORCE ROW LEVEL SECURITY")
            conn.execute("UPDATE app.site_results SET crawled_at = crawled_at - interval '100 days'")
            conn.execute("ALTER TABLE app.site_results FORCE ROW LEVEL SECURITY")
        again = self.page.post("/api/awards/review", json={"awards": [{"id": "demo", "editions": None}]}).json()
        self.assertEqual(again["counts"]["reuse"], 3)
        self.page.put("/api/settings", json={"reuse_days": 30, "time_zone": "UTC"})
        after = self.page.get(f"/api/reviews/{again['id']}").json()
        self.assertEqual((after["counts"]["outdated"], after["source"], after["total"]), (3, again["source"], 3))
        self.assertNotEqual(after["stamp"], again["stamp"])
        self.assertEqual(self.page.post(f"/api/reviews/{again['id']}/start", json={"seen": again["stamp"], "refresh": "none"}, headers={"Idempotency-Key": uuid.uuid4().hex}).status_code, 409)

    def test_a_partial_retry_adds_and_a_failed_one_hides_nothing(self):
        d = self.add(definition(editions=("1",)), {"1": ["a.test", "b.test"]})
        self.collect("demo")
        self.web.pages = pages_for(d, {"1": ["c.test", 404]})
        self.collect("demo")
        both = self.page.post("/api/awards/review", json={"awards": [{"id": "demo", "editions": ["1"]}]}).json()
        self.assertEqual(both["total"], 3)
        self.web.pages.clear()
        self.collect("demo")
        self.assertEqual(self.page.post("/api/awards/review", json={"awards": [{"id": "demo", "editions": ["1"]}]}).json()["total"], 3)
        listed = self.listed()["editions"][0]
        self.assertEqual((listed["complete"]["sites"], listed["attempt"]["state"]), (2, "failed"))
        self.assertEqual(self.listed()["saved"]["sites"], 1)      # the newest collection that found any

    def test_the_website_list_as_a_file(self):
        done = self.ready()
        review = self.page.post("/api/awards/review", json={"job": done["job"]["id"]}).json()
        reply = self.page.get(f"/api/reviews/{review['id']}/websites.csv")
        rows = list(csvlib.reader(io.StringIO(reply.text)))
        self.assertEqual(rows[0], ["author_website_url", "source_url", "source_award"])
        self.assertEqual(len(rows) - 1, 6)      # one per website and page
        self.assertIn("attachment", reply.headers["content-disposition"])
        self.assertNotIn("<b>", reply.headers["content-disposition"])
        self.assertEqual(self.other.get(f"/api/reviews/{review['id']}/websites.csv").status_code, 404)
        again = self.page.post("/api/reviews", content=reply.content, headers={"X-File-Name": "back.csv", "Content-Type": "application/octet-stream"}).json()
        self.assertEqual(again["total"], 4)      # it can be uploaded again
        self.assertIsNone(again["source"])

    def test_nothing_to_review_names_the_edition(self):
        self.ready()
        reply = self.page.post("/api/awards/review", json={"awards": [{"id": "bookfest", "editions": ["fall-2024"]}]})
        self.assertEqual(reply.status_code, 409)
        self.assertIn("Fall 2024", reply.json()["detail"])


if __name__ == "__main__":
    unittest.main()
