"""Classifying a list against the database. Offline; made-up addresses."""

import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from author_crawler import db, planning
from author_crawler.ingest import ListPlan, PlannedSite
from author_crawler.utils import page_key

TODAY = date(2026, 12, 17)


def stamp(days_ago: int, today: date = TODAY) -> str:
    """A stored UTC time that is local noon, `days_ago` local days before `today`."""
    local = datetime.combine(today - timedelta(days=days_ago), time(12, 0)).astimezone()
    return local.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def make_plan(*urls) -> ListPlan:
    plan = ListPlan(file_name="l.csv")
    plan.sites = [PlannedSite(u, page_key(u)) for u in urls]
    return plan


class Classify(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        p = patch.object(db, "DB_PATH", self.tmp / "x.db")
        p.start()
        self.addCleanup(p.stop)
        db.init_db()

    def add(self, url, *, crawled=None, snapshot=True, legacy=False, created=None, **row):
        with db.get_conn() as c:
            c.execute("INSERT INTO authors (url, created_at) VALUES (?, ?)", (url, created or stamp(1)))
            for k, v in row.items():
                c.execute(f"UPDATE authors SET {k} = ? WHERE url = ?", (v, url))
            if snapshot:
                c.execute("INSERT INTO site_results (url, crawled_at, legacy, author_emails) VALUES (?, ?, ?, 'a@example.test')",
                          (url, crawled, int(legacy)))

    def kinds(self, *urls, reuse_days=180):
        review = planning.classify(make_plan(*urls), reuse_days, today=TODAY)
        return {s.url: (s.kind, s.age_days) for s in review.sites}, review

    def test_new_site(self):
        got, review = self.kinds("https://new.example.com")
        self.assertEqual(got, {"https://new.example.com": ("new", None)})
        self.assertEqual(review.counts, {"new": 1, "reuse": 0, "outdated": 0, "retry": 0})

    def test_the_boundary_is_day_180_reuse_day_181_outdated(self):
        self.add("https://d180.example.com", crawled=stamp(180))
        self.add("https://d181.example.com", crawled=stamp(181))
        got, _ = self.kinds("https://d180.example.com", "https://d181.example.com")
        self.assertEqual(got["https://d180.example.com"], ("reuse", None))
        self.assertEqual(got["https://d181.example.com"], ("outdated", 181))

    def test_a_custom_reuse_age_moves_the_boundary(self):
        self.add("https://d30.example.com", crawled=stamp(30))
        self.add("https://d31.example.com", crawled=stamp(31))
        got, _ = self.kinds("https://d30.example.com", "https://d31.example.com", reuse_days=30)
        self.assertEqual(got["https://d30.example.com"][0], "reuse")
        self.assertEqual(got["https://d31.example.com"], ("outdated", 31))

    def test_only_the_latest_snapshot_counts(self):
        self.add("https://x.example.com", crawled=stamp(400))
        with db.get_conn() as c:
            c.execute("INSERT INTO site_results (url, crawled_at) VALUES ('https://x.example.com', ?)", (stamp(3),))
        self.assertEqual(self.kinds("https://x.example.com")[0]["https://x.example.com"][0], "reuse")

    def test_a_legacy_snapshot_of_a_young_row_is_reuse(self):
        self.add("https://young.example.com", legacy=True, created=stamp(10))
        self.assertEqual(self.kinds("https://young.example.com")[0]["https://young.example.com"], ("reuse", None))

    def test_a_legacy_snapshot_of_an_old_row_is_outdated_with_unknown_age(self):
        self.add("https://old.example.com", legacy=True, created=stamp(400))
        self.assertEqual(self.kinds("https://old.example.com")[0]["https://old.example.com"], ("outdated", None))

    def test_rows_without_a_snapshot_are_retry(self):
        self.add("https://p.example.com", snapshot=False)
        self.add("https://f.example.com", snapshot=False, crawl_status="failed")
        got, review = self.kinds("https://p.example.com", "https://f.example.com")
        self.assertEqual({k: v[0] for k, v in got.items()}, {"https://p.example.com": "retry",
                                                              "https://f.example.com": "retry"})
        self.assertEqual(review.counts["retry"], 2)

    def test_sites_match_stored_rows_by_page_key(self):
        self.add("http://www.same.example.com/", crawled=stamp(1))
        got, review = self.kinds("https://same.example.com")
        self.assertEqual(got["https://same.example.com"][0], "reuse")
        self.assertEqual(review.sites[0].stored_url, "http://www.same.example.com/")

    def test_the_list_s_problems_are_carried_into_the_review(self):
        plan = make_plan("https://a.example.com")
        plan.unusable, plan.blocked, plan.repeated = [(3, "not a url")], 2, 1
        review = planning.classify(plan, 180, today=TODAY)
        self.assertEqual((review.unusable, review.blocked, review.repeated, review.reuse_days),
                         ([(3, "not a url")], 2, 1, 180))

    def test_classify_writes_nothing(self):
        self.add("https://a.example.com", crawled=stamp(500))
        with db.get_conn() as c:
            before = {t: c.execute(f"SELECT * FROM {t}").fetchall() for t in ("authors", "site_results", "run_sites")}
        self.kinds("https://a.example.com", "https://b.example.com")
        with db.get_conn() as c:
            after = {t: c.execute(f"SELECT * FROM {t}").fetchall() for t in before}
        self.assertEqual([list(map(tuple, v)) for v in before.values()], [list(map(tuple, v)) for v in after.values()])

    def test_reuse_days_setting_default_and_bad_values(self):
        self.assertEqual(planning.reuse_days(), 180)
        db.set_setting("reuse_days", 30)
        self.assertEqual(planning.reuse_days(), 30)
        db.set_setting("reuse_days", "garbage")
        self.assertEqual(planning.reuse_days(), 180)
        db.set_setting("reuse_days", 99999)
        self.assertEqual(planning.reuse_days(), 180)
