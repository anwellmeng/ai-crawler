"""A run's list of sites doesn't change because another run imported the same site."""

import asyncio
import csv
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import analyze, crawl, db, runner

ALPHA, BETA, GAMMA = "https://alpha.example.com", "https://beta.example.org", "https://gamma.example.com"


def scope_sql(batch_id, run_id):
    """What the real stages do, written out (older code has no db.scope)."""
    if run_id is not None:
        return " AND url IN (SELECT url FROM run_sites WHERE run_id = ?)", (run_id,)
    if batch_id is not None:
        return " AND batch_id = ?", (batch_id,)
    return "", ()


async def _ok():
    return None


class Membership(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for p in (patch.object(db, "DB_PATH", self.tmp / "x.db"),
                  patch.object(runner, "OUTPUTS_DIR", self.tmp / "out"),
                  patch.object(analyze, "check_llm", lambda: _ok()),
                  patch.object(crawl, "check_browser", lambda: _ok()),
                  patch.object(crawl, "crawl", self.fake_crawl),
                  patch.object(analyze, "analyze", self.fake_analyze),
                  patch.object(crawl, "rescan", self.fake_rescan)):
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        self.crawled: list[str] = []      # every URL the fake browser was asked for, in order
        self.hang_after: str | None = None  # crawl this site, then wait to be stopped
        self.version = 0                  # makes each analysis's address different

    # ── the stages, as fakes that select rows the way the real ones do ──

    async def fake_crawl(self, concurrency=None, on_progress=None, batch_id=None, run_id=None):
        where, params = scope_sql(batch_id, run_id)
        with db.get_conn() as c:
            urls = [r["url"] for r in c.execute(
                "SELECT url FROM authors WHERE crawl_status = 'pending'" + where + " ORDER BY rowid", params)]
        for url in urls:
            self.crawled.append(url)
            crawl._mark_crawled(url, f"page of {url} " * 10, None)
            if url == self.hang_after:
                await asyncio.sleep(60)
        return 0

    async def fake_analyze(self, concurrency=None, on_progress=None, batch_id=None, usage=None, run_id=None):
        where, params = scope_sql(batch_id, run_id)
        with db.get_conn() as c:
            urls = [r["url"] for r in c.execute(
                "SELECT url FROM authors WHERE crawl_status = 'crawled' AND analyze_status = 'pending'"
                + where, params)]
        for url in urls:
            name = url.split("//")[1].split(".")[0]
            self.version += 1
            analyze._mark_done(url, [f"{name}{self.version}@example.com"], [], [], [], "ok", "", [url])
        return 0

    async def fake_rescan(self, concurrency=None, on_progress=None, batch_id=None, run_id=None):
        return 0

    # ── helpers ──

    def write_list(self, name, *urls):
        path = self.tmp / name
        path.write_text("url\n" + "".join(f"{u}\n" for u in urls))
        return path

    def run_list(self, path, hang_after=None):
        self.hang_after = hang_after
        r = runner.Run()
        run_id = r.start(path)
        if hang_after:
            for _ in range(500):
                if self.crawled and self.crawled[-1] == hang_after:
                    break
                time.sleep(0.01)
            r.stop()
        r.join(10)
        return r, run_id

    def csv_of(self, run_id):
        with open(db.get_run(run_id)["csv_path"], newline="") as f:
            return {row["url"]: row for row in csv.DictReader(f)}

    # ── tests ──

    def test_overlapping_lists_keep_both_sites_and_reuse_the_other_runs_result(self):
        _, run_a = self.run_list(self.write_list("a.csv", ALPHA, BETA), hang_after=ALPHA)
        self.assertEqual(db.get_run(run_a)["state"], "stopped")
        self.assertEqual(self.crawled, [ALPHA])

        _, run_b = self.run_list(self.write_list("b.csv", BETA, GAMMA))
        self.assertEqual(db.get_run(run_b)["state"], "finished")
        self.assertEqual(self.crawled, [ALPHA, BETA, GAMMA])
        beta_by_b = self.csv_of(run_b)[BETA]["author_emails"]

        r = runner.Run()
        r.resume(run_a)
        r.join(10)
        self.assertEqual(db.get_run(run_a)["state"], "finished")
        rows = self.csv_of(run_a)
        self.assertEqual(list(rows), [ALPHA, BETA])           # Alpha and Beta, in the list's order
        self.assertEqual(rows[BETA]["author_emails"], beta_by_b)  # B's result for Beta ...
        self.assertEqual(self.crawled.count(BETA), 1)          # ... without a second crawl
        self.assertEqual(db.get_run(run_a)["sites"], 2)
        self.assertEqual(list(self.csv_of(run_b)), [BETA, GAMMA])

    def test_a_resumed_older_run_flags_addresses_a_later_run_exported(self):
        _, run_a = self.run_list(self.write_list("a.csv", ALPHA, BETA), hang_after=ALPHA)
        _, run_b = self.run_list(self.write_list("b.csv", BETA, GAMMA))
        beta_address = self.csv_of(run_b)[BETA]["author_emails"]
        with db.get_conn() as c:   # B's export recorded it, under B's (later) batch
            self.assertEqual([r["address"] for r in c.execute("SELECT address FROM exported "
                                                              "WHERE batch_id = ?", (db.get_run(run_b)["batch_id"],))
                              if r["address"] == beta_address], [beta_address])
        r = runner.Run()
        r.resume(run_a)
        r.join(10)
        path = Path(db.get_run(run_a)["csv_path"])
        with path.with_name(f"{path.stem}-hypermail.csv").open(newline="") as f:
            flags = {row["email"]: row["exported_before"] for row in csv.DictReader(f)}
        self.assertTrue(flags[beta_address])                       # B exported it first
        (alpha_address,) = [a for a in flags if a.startswith("alpha")]
        self.assertEqual(flags[alpha_address], "")                 # A's own export is not "before"

    def test_a_stopped_run_pins_its_sites_before_writing_its_csv(self):
        _, first = self.run_list(self.write_list("b.csv", BETA))   # Beta analysed by an earlier run
        self.assertEqual(db.get_run(first)["state"], "finished")
        _, run_a = self.run_list(self.write_list("a.csv", ALPHA, BETA), hang_after=ALPHA)
        self.assertEqual(db.get_run(run_a)["state"], "stopped")
        with db.get_conn() as c:
            pins = {r["url"]: r["result_id"] for r in c.execute("SELECT * FROM run_sites WHERE run_id = ?", (run_a,))}
        self.assertIsNotNone(pins[BETA])
        self.assertIsNone(pins[ALPHA])      # not analysed yet: nothing to pin


class ListStorage(unittest.TestCase):
    """read_list and store_list: what the file says, and what the database keeps."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        p = patch.object(db, "DB_PATH", self.tmp / "x.db")
        p.start()
        self.addCleanup(p.stop)
        db.init_db()

    def q(self, sql, *params):
        with db.get_conn() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def test_read_list_writes_nothing_and_keeps_every_source_of_a_site(self):
        from author_crawler import ingest
        path = self.tmp / "awards.csv"
        path.write_text(
            "url,source_url\n"
            "https://alpha.example.com,https://prize.example.org/2024/alpha\n"
            "https://beta.example.org,\n"
            "https://www.alpha.example.com/,https://other.example.net/winners\n"   # the same site again
            "https://alpha.example.com,https://prize.example.org/2024/alpha\n"     # the same pair again
            "https://shop.amazon.com/x,https://prize.example.org/y\n"              # blocked
            "not a link,\n")
        plan = ingest.read_list(path)
        self.assertEqual(self.q("SELECT * FROM authors"), [])
        self.assertEqual([s.url for s in plan.sites], ["https://alpha.example.com", "https://beta.example.org"])
        self.assertEqual(plan.sites[0].sources, [("https://prize.example.org/2024/alpha", "prize.example.org"),
                                                 ("https://other.example.net/winners", "other.example.net")])
        self.assertEqual(plan.sites[1].sources, [("", "awards")])
        self.assertEqual((plan.file_name, plan.repeated, plan.blocked, plan.unusable),
                         ("awards.csv", 2, 1, [(7, "not a link")]))

    def test_store_list_keeps_both_sources_in_the_run_and_authors_provenance_as_before(self):
        from author_crawler import ingest
        path = self.tmp / "awards.csv"
        path.write_text(
            "url,source_url\n"
            "https://alpha.example.com,https://prize.example.org/2024/alpha\n"
            "https://beta.example.org,https://prize.example.org/2024/beta\n"
            "https://alpha.example.com,https://other.example.net/winners\n")
        run_id = db.create_run("awards.csv")
        batch = ingest.store_list(ingest.read_list(path), run_id)
        self.assertEqual(batch, 1)
        self.assertEqual([(r["url"], r["position"]) for r in
                          self.q("SELECT * FROM run_sites WHERE run_id = ? ORDER BY position", run_id)],
                         [("https://alpha.example.com", 0), ("https://beta.example.org", 1)])
        self.assertEqual([(r["url"][8:13], r["source_url"], r["position"]) for r in
                          self.q("SELECT * FROM run_sources WHERE run_id = ? ORDER BY url, position", run_id)],
                         [("alpha", "https://prize.example.org/2024/alpha", 0),
                          ("alpha", "https://other.example.net/winners", 1),
                          ("beta.", "https://prize.example.org/2024/beta", 0)])
        # authors: the file's first source, as ingest always recorded
        self.assertEqual(self.q("SELECT source_url FROM authors WHERE url = 'https://alpha.example.com'"),
                         [{"source_url": "https://prize.example.org/2024/alpha"}])

    def test_the_run_uses_the_stored_url_of_a_site_found_by_page_key(self):
        from author_crawler import ingest
        with db.get_conn() as conn:
            conn.execute("INSERT INTO authors (url, batch_id) VALUES ('http://www.alpha.example.com/', 1)")
        path = self.tmp / "l.csv"
        path.write_text("url\nhttps://alpha.example.com\n")
        run_id = db.create_run("l.csv")
        ingest.store_list(ingest.read_list(path), run_id)
        self.assertEqual([r["url"] for r in self.q("SELECT url FROM run_sites")], ["http://www.alpha.example.com/"])
        self.assertEqual(len(self.q("SELECT * FROM authors")), 1)

    def test_list_errors_carry_todays_wording(self):
        from author_crawler import ingest
        for text, words in (("name,a,b\nBob,https://x.example.com,https://y.example.com\n", "more than one column"),
                            ("hello\nworld\n", "no usable URL"),
                            ("url,contact_links\nhttps://x.example.com,\n", "looks like an export")):
            path = self.tmp / "bad.csv"
            path.write_text(text)
            with self.assertRaises(ingest.ListError) as caught:
                ingest.read_list(path)
            self.assertIn(words, caught.exception.message)
        with self.assertRaises(ingest.ListError):
            ingest.read_list(self.tmp / "missing.csv")
        self.assertEqual(self.q("SELECT * FROM authors"), [])
