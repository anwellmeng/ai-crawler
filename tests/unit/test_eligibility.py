"""The evaluation: statuses, recipients, counts and the mailing list from one set of rules."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import db, eligibility, history, mail, runstate, suppress
from tests.unit.runfix import make_run

A, B, C = "https://a.test/", "https://b.test/", "https://c.test/inner"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for p in (patch.object(db, "DB_PATH", self.tmp / "x.db"),
                  patch.object(suppress, "DO_NOT_EMAIL", self.tmp / "do_not_email.csv")):
            p.start()
            self.addCleanup(p.stop)
        db.init_db()

    def dead(self, problems):
        p = patch.object(mail, "check_domains", lambda domains: {d: problems[d] for d in domains if d in problems})
        p.start()
        self.addCleanup(p.stop)

    def listed(self, *entries):
        suppress.DO_NOT_EMAIL.write_text("\n".join(entries) + "\n")

    def site(self, ev, url):
        return next(w for w in ev.websites if w["url"] == url)


class TestStatuses(Base):
    def test_the_only_address_on_the_list_makes_the_site_do_not_email(self):
        run = make_run([{"url": A, "author": ["jane@a.test"]}])
        self.assertEqual(self.site(eligibility.load(run), A)["status"], "ok")
        self.listed("jane@a.test")
        ev = eligibility.load(run)
        self.assertEqual(self.site(ev, A)["status"], "do not email")
        self.assertEqual(ev.recipients, [])
        self.assertEqual(eligibility.mailing_rows(ev), [])
        self.assertEqual(ev.counts["websites"], {"do not email": 1})
        self.assertEqual(ev.counts["blocked"]["listed"], 1)
        self.assertEqual([a["state"] for a in self.site(ev, A)["addresses"]], ["listed"])

    def test_a_dead_domain_moves_the_address_to_check_by_hand(self):
        self.dead({"gone.test": "domain does not exist"})
        run = make_run([{"url": A, "author": ["jane@gone.test"]}])
        ev = eligibility.load(run)
        site = self.site(ev, A)
        self.assertEqual((site["status"], ev.recipients), ("check by hand", []))
        self.assertIn("gone.test: domain does not exist", site["note"])
        (entry,) = site["addresses"]
        self.assertEqual((entry["state"], entry["reason"]), ("dead", "domain does not exist"))
        self.assertEqual(ev.counts["blocked"]["dead"], 1)

    def test_check_emails_are_unverified_and_never_recipients(self):
        run = make_run([{"url": A, "check": ["maybe@a.test"]}])
        ev = eligibility.load(run)
        self.assertEqual(self.site(ev, A)["status"], "check by hand")
        self.assertEqual([a["state"] for a in self.site(ev, A)["addresses"]], ["unverified"])
        self.assertEqual((ev.recipients, ev.counts["blocked"]["unverified"]), ([], 1))

    def test_form_only_and_nothing_found(self):
        run = make_run([{"url": A, "links": ["https://a.test/contact"]}, {"url": B}])
        ev = eligibility.load(run)
        self.assertEqual([w["status"] for w in ev.websites], ["form only", "nothing found"])


class TestManyToMany(Base):
    def test_one_address_on_two_sites_is_one_recipient_with_both_sites(self):
        run = make_run([{"url": A, "author": ["jane@a.test"], "pages": {"jane@a.test": "https://a.test/contact"}},
                        {"url": B, "rep": ["Jane@A.test"]}])
        ev = eligibility.load(run)
        (person,) = ev.recipients
        self.assertEqual((person["type"], person["sites"]), ("author", [A, B]))
        self.assertEqual(person["pages"], {A: "https://a.test/contact"})
        first, second = (self.site(ev, u)["addresses"][0] for u in (A, B))
        self.assertEqual((first["state"], first["also_on"]), ("eligible", [B]))
        self.assertEqual((second["state"], second["also_on"]), ("repeat", [A]))
        self.assertEqual(self.site(ev, B)["status"], "repeat")
        self.assertEqual(ev.counts["recipients"]["eligible"], 1)
        self.assertEqual(len(eligibility.mailing_rows(ev)), 1)

    def test_two_addresses_on_one_site_are_both_listed_under_it(self):
        run = make_run([{"url": A, "author": ["jane@a.test"], "rep": ["agent@a.test"]}])
        ev = eligibility.load(run)
        self.assertEqual([(a["address"], a["column"]) for a in self.site(ev, A)["addresses"]],
                         [("jane@a.test", "author_emails"), ("agent@a.test", "rep_emails")])
        self.assertEqual([r["address"] for r in ev.recipients], ["jane@a.test", "agent@a.test"])

    def test_every_source_of_a_site_is_kept(self):
        run = make_run([{"url": A, "author": ["jane@a.test"],
                         "sources": [("https://award.test/1", "award.test"), ("https://other.test/2", "other.test")]}])
        ev = eligibility.load(run)
        self.assertEqual([s["source_url"] for s in self.site(ev, A)["sources"]],
                         ["https://award.test/1", "https://other.test/2"])
        self.assertEqual(eligibility.mailing_rows(ev)[0][4:6], ["award.test", "https://award.test/1"])


class TestEvidence(Base):
    def test_page_comes_from_email_sources_and_is_none_for_a_legacy_result(self):
        run = make_run([{"url": A, "author": ["jane@a.test", "x@a.test"], "pages": {"jane@a.test": "https://a.test/c"}},
                        {"url": B, "author": ["old@b.test"], "legacy": True}])
        ev = eligibility.load(run)
        self.assertEqual([a["page"] for a in self.site(ev, A)["addresses"]], ["https://a.test/c", None])
        self.assertEqual([a["page"] for a in self.site(ev, B)["addresses"]], [None])
        self.assertEqual(ev.recipient("old@b.test")["pages"], {})

    def test_site_facts_are_carried(self):
        run = make_run([{"url": A}])
        # make_run pins the crawl at 2026-03-04 05:06:07 UTC.
        for zone, expected in (("America/Los_Angeles", "2026-03-03"),
                               ("America/New_York", "2026-03-04"),
                               ("Pacific/Kiritimati", "2026-03-04")):
            with self.subTest(zone=zone), runstate.in_time_zone(zone):
                site = self.site(eligibility.load(run), A)
                self.assertEqual(site["checked_on"], expected)
                self.assertEqual((site["refresh_error"], site["refreshing"]), (None, False))


class TestCountsAndSelection(Base):
    def setUp(self):
        super().setUp()
        self.dead({"gone.test": "no mail server"})
        self.run = make_run([
            {"url": A, "author": ["jane@a.test", "dead@gone.test"], "rep": ["agent@a.test"], "check": ["c@a.test"]},
            {"url": "https://b.test/x", "rep": ["pub@b.test"], "author": ["listed@b.test"]},
            {"url": "https://c.test/", "author": ["old@c.test", "skip@c.test"]},
        ])
        self.listed("listed@b.test")
        db.init_db()
        with db.get_conn() as conn:
            conn.execute("INSERT INTO exported VALUES ('old@c.test', 1, '2026-01-02 12:00:00')")
            conn.execute("INSERT INTO run_exclusions (run_id, address) VALUES (?, 'skip@c.test')", (self.run,))

    def test_counts_never_count_an_address_twice(self):
        ev = eligibility.load(self.run)
        r = ev.counts["recipients"]
        self.assertEqual([p["address"] for p in ev.recipients], ["jane@a.test", "agent@a.test", "pub@b.test",
                                                                  "old@c.test", "skip@c.test"])
        self.assertEqual(r, {"eligible": 5, "selected": 3, "authors": 1, "reps": 2, "previously_exported": 1,
                             "excluded": 1, "publisher_possible": 1})
        self.assertEqual(ev.counts["blocked"], {"listed": 1, "dead": 1, "unverified": 1, "repeat": 0})
        self.assertEqual(sum(ev.counts["websites"].values()), 3)

    def test_default_selection_leaves_out_excluded_and_previously_exported(self):
        ev = eligibility.load(self.run)
        rows = eligibility.mailing_rows(ev)
        self.assertEqual([r[0] for r in rows], ["jane@a.test", "agent@a.test", "pub@b.test"])
        old = ev.recipient("old@c.test")
        self.assertTrue(old["previously_exported"]["legacy"])
        self.assertEqual(old["previously_exported"]["date"], "2026-01-02")
        self.assertFalse(old["selected_by_default"])
        self.assertTrue(ev.recipient("pub@b.test")["publisher_possible"])
        self.assertTrue(ev.recipient("pub@b.test")["selected_by_default"])
        self.assertEqual(rows[2][2], "yes")

    def test_an_address_both_excluded_and_previously_exported_counts_once(self):
        with db.get_conn() as conn:
            conn.execute("INSERT INTO exported VALUES ('skip@c.test', 1, '2026-01-02 12:00:00')")
        r = eligibility.load(self.run).counts["recipients"]
        self.assertEqual((r["excluded"], r["previously_exported"], r["selected"]), (1, 1, 3))

    def test_a_selection_picks_among_eligible_recipients_only(self):
        ev = eligibility.load(self.run)
        rows = eligibility.mailing_rows(ev, ["OLD@c.test", "listed@b.test", "dead@gone.test", "c@a.test",
                                             "nobody@x.test", "jane@a.test"])
        self.assertEqual([r[0] for r in rows], ["jane@a.test", "old@c.test"])
        self.assertEqual(rows[1][6], "2026-01-02")
        self.assertEqual(eligibility.mailing_rows(ev, []), [])

    def test_an_address_from_a_saved_run_is_previously_exported_and_not_legacy(self):
        history.finish_export(history.begin_export(self.run, self.tmp / "m.csv", [("jane@a.test", "author", A)]))
        ev = eligibility.load(self.run)
        self.assertFalse(ev.recipient("jane@a.test")["selected_by_default"])
        self.assertFalse(ev.recipient("jane@a.test")["previously_exported"]["legacy"])


class TestProtections(Base):
    def test_a_recheck_that_finds_a_domain_dead_drops_it(self):
        run = make_run([{"url": A, "author": ["jane@a.test", "joe@b.test"]}])
        self.assertEqual(len(eligibility.load(run).recipients), 2)  # cached as fine
        self.dead({"a.test": "domain does not exist"})
        self.assertEqual(len(eligibility.load(run).recipients), 2)  # the cache still says fine
        ev = eligibility.load(run, recheck_domains={"a.test"})
        self.assertEqual([r["address"] for r in ev.recipients], ["joe@b.test"])
        self.assertEqual(ev.counts["blocked"]["dead"], 1)
