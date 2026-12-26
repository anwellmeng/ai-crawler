"""The hosted route must give what the desktop gives. Random made-up lists go through
runner.run_pipeline on a desktop database and through Postgres, a new workspace for every phase, and
are compared. The stages are the real ones; the browser and Claude are fakes whose answer depends only
on the site and the pass. Skipped without TEST_DATABASE_URL."""

import asyncio
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

psycopg = pytest.importorskip("psycopg")

from author_crawler import analyze, crawl, db, eligibility, planning, runner, runstate  # noqa: E402
from author_crawler.ingest import ListPlan, PlannedSite, store_list  # noqa: E402
from author_crawler.utils import page_key  # noqa: E402
from author_crawler.web import phases, workspace  # noqa: E402
from author_crawler.web.store import Store  # noqa: E402
from tests.fakes import fake_anthropic, message, reply  # noqa: E402
from tests.unit.test_crawl import CAPTCHA, _fake_result  # noqa: E402
from tests.unit.test_web_store import Base  # noqa: E402

PROSE = "I write novels about the sea and the people who live beside it, and I visit schools and libraries. " * 3
KINDS = ("mail", "agent", "unverified", "nothing", "missing", "missing elsewhere", "missing and down", "down", "wall",
         "short", "refused", "garbage")


class World:
    """What each site shows and what Claude says about it, by (site, pass)."""

    def __init__(self, seed, sites):
        self.random, self.sites, self.now = random.Random(seed), sites, 0
        self.kinds = {}

    def next_pass(self):
        self.now += 1
        for url in self.sites:
            self.kinds[(url, self.now)] = self.random.choice(KINDS)

    async def arun(self, url, config=None):
        root = next(s for s in self.sites if url.startswith(s))
        kind, name = self.kinds[(root, self.now)], root.split("//")[1].split(".")[0]
        if url != root:
            if kind == "missing and down":
                return _fake_result(success=False, error_message="net::ERR_CONNECTION_REFUSED")
            return _fake_result(f"{PROSE} kind=mail Write to {name}{self.now}@{name}.example")
        text = f"{PROSE} kind={kind.replace(' ', '-')} pass={self.now} name={name} "
        if kind == "down":
            return _fake_result(success=False, error_message="net::ERR_NAME_NOT_RESOLVED")
        if kind == "wall":
            return _fake_result(CAPTCHA)
        if kind == "short":
            return _fake_result("Welcome to my little website, more is coming here.")
        if kind == "mail":
            text += f"Write to {name}{self.now}@{name}.example"
        if kind == "agent":
            text += "My agent is agent@shared.example"
        if kind.startswith("missing"):
            text += f"[Contact]({'https://elsewhere.example' if 'elsewhere' in kind else root}/contact)"
        return _fake_result(text)

    async def claude(self, **request):
        text = request["messages"][0]["content"]
        found = re.findall(r"Write to (\S+@\S+)", text)
        usage = (100 + len(text) % 50, 10)
        if found:
            return message(reply([(found[-1], "author")]), usage=usage)
        kind = re.search(r"kind=(\S+)", text)[1]
        if kind == "refused":
            return message(None, stop_reason="refusal", category="other", usage=usage)
        if kind == "garbage":
            return message("not json", usage=usage)
        if kind.startswith("missing"):
            return message(reply(page_status="contact_page_missing", contact_page_url=re.search(r"\((\S+/contact)\)", text)[1]), usage=usage)
        emails = {"agent": [("agent@shared.example", "rep")], "unverified": [("guess@nowhere.example", "author")]}.get(kind, [])
        return message(reply(emails), usage=usage)


class Hosted(Base):
    def setUp(self):
        self.store = Store(self.url)
        self.user = self.person()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.desktop = Path(folder.name) / "desktop.db"
        self.out = Path(folder.name) / "out.csv"
        for p in (patch.object(crawl, "CRAWL_RETRY_DELAY", 0), patch.object(crawl, "CRAWL_SECOND_PASS_PAUSE", 0),
                  patch.object(db, "DB_PATH", Path(folder.name) / "never-used.db")):
            p.start()
            self.addCleanup(p.stop)
        with db.using(self.desktop):
            db.init_db()
        zone = patch.dict(os.environ, {"TZ": "UTC"})      # for the whole test: localtime reads it each time
        zone.start()
        time.tzset()
        self.addCleanup(time.tzset)      # after the next line's, which puts the computer's own back
        self.addCleanup(zone.stop)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with psycopg.connect(cls.url, autocommit=True) as conn:
            conn.execute("GRANT crawler_app TO CURRENT_USER WITH SET TRUE")

    def person(self, zone=None):
        user = uuid.uuid4()
        with self.owner() as conn:
            conn.execute("INSERT INTO app.users (id, email, active) VALUES (%s, %s, false)", (user, f"{user}@people.example"))
            if zone:
                conn.execute("INSERT INTO app.user_settings (owner_id, time_zone) VALUES (%s, %s)", (user, zone))
        return user

    def world(self, seed, count=12):
        world = World(seed, [f"https://site{i}.example" for i in range(count)])

        class Browser:
            def __init__(self, **_):
                pass

            async def __aenter__(self):
                return world

            async def __aexit__(self, *_):
                return False
        for p in (patch.object(crawl, "AsyncWebCrawler", Browser),
                  patch.object(analyze, "AsyncAnthropic", fake_anthropic(side_effect=world.claude))):
            p.start()
            self.addCleanup(p.stop)
        return world

    @staticmethod
    def plan(urls):
        return ListPlan("list.csv", [PlannedSite(u, page_key(u), [(f"https://award.example/{i}", "award.example"), ("", "list")][: 1 + i % 2],
                                                 [("bookfest", "fall-2024", f"https://award.example/{i}")] if i % 3 == 0 else [])
                                     for i, u in enumerate(urls)])

    # ── The two routes ──

    def desktop_run(self, plan, refresh):
        # The desktop's own way: DB_PATH and the computer's zone, which its worker threads see too.
        with patch.object(db, "DB_PATH", self.desktop):
            review = planning.classify(plan, 180)
            wanted = [s.url for s in review.outdated()][::2] if refresh else []
            run = db.create_run(plan.file_name)
            batch = store_list(plan, run_id=run)
            db.update_run(run, batch_id=batch)
            runstate.apply_review(run, {s.key: s.kind for s in review.sites}, wanted)
            usage = analyze.Usage()
            asyncio.run(runner.run_pipeline(None, ingest_first=False, scoped=True, batch_id=batch, run_id=run,
                                            out_path=self.out, usage=usage))
            return self.shown(run, review, (usage.input_tokens, usage.output_tokens))

    def hosted_phases(self, run):
        done = []
        while True:
            with self.store.as_user(self.user) as conn:
                ws = workspace.open_run(conn, run)
            with ws:
                phase = phases.next_phase(ws)
                if phase is None:
                    return done
                done.append(phase)
                self.assertLess(len(done), 9, done)
                asyncio.run(phases.run_phase(ws, phase))
                with self.store.as_user(self.user) as conn:
                    ws.save(conn)

    def hosted_run(self, plan, refresh):
        with self.store.as_user(self.user) as conn:
            review = workspace.classify(conn, plan)
        wanted = [s.url for s in review.outdated()][::2] if refresh else []
        with self.store.as_user(self.user) as conn:
            run = workspace.create_run(conn, plan, kinds={s.key: s.kind for s in review.sites}, refresh=wanted)
        self.done = self.hosted_phases(run)
        return self.look(run, review)

    def look(self, run, review=None):
        with self.store.as_user(self.user) as conn:
            ws = workspace.open_run(conn, run, markdown=False)
        with ws:
            row = db.get_run(ws.run_id)
            return self.shown(ws.run_id, review, (row["input_tokens"], row["output_tokens"]))

    @staticmethod
    def shown(run, review, tokens):
        """Everything a person could see of a run."""
        rows = [{k: v for k, v in r.items() if k != "batch_id"} for r in runstate.run_rows(run)]
        seen = eligibility.evaluate(run, entries={"site3@site3.example", "@site4.example"}, problems={"site5.example": "takes no mail"},
                                    history={}, exclusions={})
        return {"rows": rows, "counts": runstate.counts(run), "status": runstate.site_status(run), "websites": seen.websites,
                "recipients": seen.recipients, "totals": seen.counts, "tokens": tokens,
                "review": review and [(s.url, s.kind, s.age_days) for s in review.sites]}

    def age(self, days):
        with db.using(self.desktop), db.get_conn() as conn:
            conn.execute("UPDATE site_results SET crawled_at = datetime(crawled_at, ?)", (f"-{days} days",))
        with self.owner() as conn:
            conn.execute("ALTER TABLE app.site_results NO FORCE ROW LEVEL SECURITY")
            conn.execute("UPDATE app.site_results SET crawled_at = crawled_at - make_interval(days => %s) WHERE owner_id = %s", (days, self.user))
            conn.execute("ALTER TABLE app.site_results FORCE ROW LEVEL SECURITY")


class TestSameResults(Hosted):
    def test_random_lists_come_out_the_same_both_ways(self):
        kinds, phases_seen = set(), set()
        for seed in range(10):
            self.setUp()
            world = self.world(seed)
            for number in range(3):
                world.next_pass()
                urls = world.random.sample(world.sites, world.random.randint(6, 12))
                plan, refresh = self.plan(urls), world.random.random() < 0.7
                with self.subTest(seed=seed, number=number):
                    ours, theirs = self.desktop_run(plan, refresh), self.hosted_run(plan, refresh)
                    for part in ours:
                        self.assertEqual(ours[part], theirs[part], part)
                kinds |= {k for _, k, _ in ours["review"]}
                phases_seen |= set(self.done)
                self.age(world.random.choice([0, 100, 200]))
        self.assertEqual(kinds, {"new", "reuse", "outdated", "retry"})      # the lists did cover these
        self.assertEqual(phases_seen, {"crawl", "analyze", "rescan", "finish"})

    def test_a_job_killed_partway_ends_the_same(self):
        world = self.world(77)
        world.next_pass()
        plan = self.plan(world.sites)
        whole = self.desktop_run(plan, False)
        with self.store.as_user(self.user) as conn:
            run = workspace.create_run(conn, plan)
        with self.store.as_user(self.user) as conn:
            ws = workspace.open_run(conn, run)

        def die(stage, done, total):
            if done >= 5:
                raise RuntimeError("killed")
        with ws:
            with self.assertRaises(RuntimeError):
                asyncio.run(phases.run_phase(ws, "crawl", concurrency=2, on_progress=die))
            runstate.bind_results(ws.run_id, final=False)
            with self.store.as_user(self.user) as conn:
                ws.save(conn)
        crawled = []
        real = world.arun

        async def watch(url, config=None):
            crawled.append(url)
            return await real(url, config)
        world.arun = watch
        self.hosted_phases(run)
        self.assertLess(len({u for u in crawled if u in world.sites}), len(world.sites))      # the finished ones weren't visited again
        after = self.look(run)
        self.assertEqual(whole["rows"], after["rows"])
        self.assertEqual(whole["tokens"], after["tokens"])


class TestTwoAtOnce(Hosted):
    def test_two_people_at_the_same_moment_never_mix(self):
        people, wrong = {}, []
        for n in (1, 2):
            user = self.person()
            plan = self.plan([f"https://person{n}site{i}.example" for i in range(20)])
            with self.store.as_user(user) as conn:
                people[user] = (n, workspace.create_run(conn, plan))
        start = threading.Barrier(8)

        def look(user, n, run):
            start.wait()
            for _ in range(5):
                with self.store.as_user(user) as conn:
                    seen = workspace.evaluate(conn, run, entries=set(), history={})
                urls = {w["url"] for w in seen.websites}
                if len(urls) != 20 or any(f"person{n}site" not in u for u in urls):
                    wrong.append(urls)
        threads = [threading.Thread(target=look, args=(u, *v)) for u, v in people.items() for _ in range(4)]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        self.assertEqual(wrong, [])
        self.assertFalse(db.DB_PATH.exists())      # nothing fell through to the desktop's database

    def test_two_runs_of_one_person_keep_each_others_results(self):
        url = "https://shared.example"
        runs = []
        for _ in range(2):
            with self.store.as_user(self.user) as conn:
                runs.append(workspace.create_run(conn, self.plan([url])))
        open_ones = []
        for run in runs:
            with self.store.as_user(self.user) as conn:
                open_ones.append(workspace.open_run(conn, run))
        for n, ws in enumerate(open_ones):
            with ws:
                crawl._mark_crawled(url, f"page {n}", None)
                analyze._mark_done(url, [f"found{n}@shared.example"], [], [], [], "ok", "", [url])
                runstate.bind_results(ws.run_id)
                with self.store.as_user(self.user) as conn:
                    ws.save(conn)
        self.assertEqual([self.look(r)["rows"][0]["author_emails"] for r in runs], ["found0@shared.example", "found1@shared.example"])

    def test_another_person_cannot_open_a_run(self):
        with self.store.as_user(self.user) as conn:
            run = workspace.create_run(conn, self.plan(["https://mine.example"]))
        with self.assertRaises(LookupError), self.store.as_user(self.person()) as conn:
            workspace.open_run(conn, run)


class TestDetails(Hosted):
    def test_days_are_counted_in_the_persons_calendar(self):
        east, west = "Pacific/Kiritimati", "Pacific/Pago_Pago"      # 25 hours apart
        url, now = "https://edge.example", datetime.now(timezone.utc).replace(microsecond=0)

        def age(zone, when):
            with runstate.in_time_zone(zone):
                return (runstate.today() - datetime.fromisoformat(runstate.local_date(f"{when:%Y-%m-%d %H:%M:%S}")).date()).days
        moment = next(m for m in (now - timedelta(days=180, minutes=30 * h) for h in range(48))
                      if {age(east, m), age(west, m)} == {180, 181})
        for zone in (east, west):
            user = self.person(zone)
            with self.store.as_user(user) as conn:
                site = conn.execute("INSERT INTO app.sites (owner_id, page_key, url, crawl_status, analyze_status, author_emails) VALUES "
                                    "(%s, %s, %s, 'crawled', 'done', '') RETURNING id", (user, page_key(url), url)).fetchone()["id"]
                conn.execute("INSERT INTO app.site_results (owner_id, site_id, crawled_at, analyzed_at, author_emails) VALUES (%s, %s, %s, %s, '')",
                             (user, site, moment, moment))
                review = workspace.classify(conn, self.plan([url]))
            self.assertEqual(review.sites[0].kind, "reuse" if age(zone, moment) == 180 else "outdated", zone)

    def test_a_screen_never_touches_page_text(self):
        with self.store.as_user(self.user) as conn:
            run = workspace.create_run(conn, self.plan(["https://text.example"]))
            conn.execute("UPDATE app.sites SET markdown = 'the page', crawl_status = 'crawled'")
        with self.store.as_user(self.user) as conn:
            ws = workspace.open_run(conn, run, markdown=False)
        with ws:
            with db.get_conn() as local:
                self.assertIsNone(local.execute("SELECT markdown FROM authors").fetchone()[0])
                local.execute("UPDATE authors SET crawl_error = 'note'")
            with self.assertRaises(ValueError):
                asyncio.run(phases.run_phase(ws, "analyze"))
            with self.store.as_user(self.user) as conn:
                ws.save(conn)
                row = conn.execute("SELECT markdown, crawl_error FROM app.sites").fetchone()
        self.assertEqual((row["markdown"], row["crawl_error"]), ("the page", "note"))

    def test_an_unchecked_domain_is_not_sendable(self):
        with self.store.as_user(self.user) as conn:
            run = workspace.create_run(conn, self.plan(["https://new.example"]))
        with self.store.as_user(self.user) as conn:
            ws = workspace.open_run(conn, run)
        with ws:
            crawl._mark_crawled("https://new.example", "page", None)
            analyze._mark_done("https://new.example", ["jane@new.example"], [], [], [], "ok", "", ["https://new.example"])
            runstate.bind_results(ws.run_id)
            with self.store.as_user(self.user) as conn:
                ws.save(conn)
        with self.store.as_user(self.user) as conn:
            self.assertEqual(workspace.evaluate(conn, run, entries=set(), history={}).recipients, [])
            self.assertEqual(workspace.domains_to_check(conn, run, entries=set()), {"new.example"})
            workspace.store_domain_checks(conn, {"new.example"}, {})
            self.assertEqual([r["address"] for r in workspace.evaluate(conn, run, entries=set(), history={}).recipients], ["jane@new.example"])
            self.assertEqual(workspace.domains_to_check(conn, run, entries=set()), set())

    def test_the_web_side_needs_no_crawler(self):
        code = ("import sys, author_crawler.web.workspace, author_crawler.web.phases, author_crawler.web.main; "
                "print([m for m in ('crawl4ai', 'playwright', 'anthropic', 'tiktoken') if m in sys.modules])")
        done = subprocess.run([sys.executable, "-c", code], env=dict(os.environ, PYTHONPATH="src"), capture_output=True, text=True)
        self.assertEqual(done.stdout.strip(), "[]", done.stderr)
