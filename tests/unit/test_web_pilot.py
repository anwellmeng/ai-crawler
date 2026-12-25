"""The pilot's coordinator, against a real Postgres. Skipped without one:

    docker run -d --rm --name crawler-test-pg -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 postgres:18
    TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres python3 -m pytest tests/unit/test_web_pilot.py
"""

import os
import re
import subprocess
import sys
import unittest

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("psycopg")
from fastapi.testclient import TestClient  # noqa: E402

from author_crawler.web.pilot import create_app  # noqa: E402

ADMIN = "a" * 40
URL = os.environ.get("TEST_DATABASE_URL", "")
SITES = ["https://a.example/", "https://b.example/", "https://c.example/"]


def _row(url, status="crawled", final=True, error=None):
    return {"url": url, "status": status, "markdown": "text" if status == "crawled" else None,
            "error": error, "final": final}


class TestPublicSide(unittest.TestCase):
    """What works without a database."""

    def setUp(self):
        self.client = TestClient(create_app("postgresql://nobody@127.0.0.1:1/none", ADMIN))

    def test_health_and_fake_sites_need_no_database(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        page = self.client.get("/fake/1/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("contact", page.text.lower())
        addresses = re.findall(r"[\w.+-]+@[\w.-]+", self.client.get("/fake/1/contact").text)
        self.assertTrue(addresses)
        self.assertTrue(all(a.rstrip(".").endswith(".example") for a in addresses), addresses)
        self.assertEqual({self.client.get(f"/fake/{n}/").status_code for n in range(1, 26) if n % 10} , {200, 404})

    def test_no_api_description_is_published(self):
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(self.client.get(path).status_code, 404)

    def test_admin_routes_need_the_admin_token(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {ADMIN}"}):
            self.assertEqual(self.client.post("/pilot/attempts", json={"urls": SITES}, headers=headers).status_code, 401)

    def test_a_short_admin_token_is_refused(self):
        with self.assertRaises(ValueError):
            create_app("postgresql://x", "short")

    def test_the_web_side_never_loads_the_browser(self):
        code = ("import sys, author_crawler.web.pilot; "
                "sys.exit(any(m.split('.')[0] in ('crawl4ai', 'playwright') for m in sys.modules))")
        env = dict(os.environ, PYTHONPATH="src")
        self.assertEqual(subprocess.run([sys.executable, "-c", code], env=env).returncode, 0)


@unittest.skipUnless(URL, "TEST_DATABASE_URL is not set")
class TestAttempts(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(create_app(URL, ADMIN))
        self.admin = {"Authorization": f"Bearer {ADMIN}"}
        self.id, self.token = self.make(SITES)

    def make(self, urls, **extra):
        reply = self.client.post("/pilot/attempts", json={"urls": urls, **extra}, headers=self.admin)
        self.assertEqual(reply.status_code, 200, reply.text)
        self.addCleanup(self.client.delete, f"/pilot/attempts/{reply.json()['id']}", headers=self.admin)
        return reply.json()["id"], reply.json()["token"]

    def call(self, what, body=None, *, token=None, attempt=None):
        return self.client.post(f"/internal/attempts/{attempt or self.id}/{what}", json=body or {},
                                headers={"Authorization": f"Bearer {token or self.token}"})

    def state(self):
        return self.client.get(f"/pilot/attempts/{self.id}", headers=self.admin).json()

    def test_a_token_opens_only_its_own_attempt(self):
        other, other_token = self.make(["https://d.example/"])
        wrong = self.call("claim", token=other_token)
        missing = self.call("claim", attempt="00000000-0000-4000-8000-000000000000")
        self.assertEqual((wrong.status_code, missing.status_code), (401, 401))
        self.assertEqual(wrong.json(), missing.json())      # doesn't tell which attempts exist
        self.assertEqual(self.call("claim", token=ADMIN).status_code, 401)

    def test_a_killed_worker_is_replaced_and_locked_out(self):
        first = self.call("claim").json()
        self.assertEqual([s["url"] for s in first["sites"]], SITES)
        self.call("sites", {"generation": first["generation"],
                            "sites": [_row(SITES[0]), _row(SITES[1], "failed", False, "blocked: x")]})
        second = self.call("claim").json()      # the first one was killed; the job is started again
        self.assertEqual([s["url"] for s in second["sites"]], SITES[1:])
        for what, extra in (("sites", {"sites": [_row(SITES[2])]}), ("heartbeat", {"stats": {}}),
                            ("finish", {"outcome": "done", "error": None, "stats": {}})):
            self.assertEqual(self.call(what, {"generation": first["generation"], **extra}).status_code, 409, what)
        self.assertEqual(self.state()["state"], "running")

    def test_a_final_site_is_never_overwritten(self):
        generation = self.call("claim").json()["generation"]
        self.call("sites", {"generation": generation, "sites": [_row(SITES[0])]})
        self.call("sites", {"generation": generation, "sites": [_row(SITES[0], "failed", True, "late"),
                                                                _row("https://not-mine.example/")]})
        rows = self.client.get(f"/pilot/attempts/{self.id}/sites", headers=self.admin).json()
        rows = {r["url"]: r for r in (rows["sites"] if isinstance(rows, dict) else rows)}
        self.assertEqual(rows[SITES[0]]["status"], "crawled")
        self.assertEqual(set(rows), set(SITES))

    def test_stop_reaches_the_worker_and_the_attempt_can_go_on(self):
        generation = self.call("claim").json()["generation"]
        self.assertFalse(self.call("heartbeat", {"generation": generation, "stats": {}}).json()["stop"])
        self.client.post(f"/pilot/attempts/{self.id}/stop", headers=self.admin)
        self.assertTrue(self.call("heartbeat", {"generation": generation, "stats": {}}).json()["stop"])
        self.call("finish", {"generation": generation, "outcome": "stopped", "error": None, "stats": {"seconds": 1}})
        self.assertEqual(self.state()["state"], "stopped")
        again = self.call("claim").json()
        self.assertFalse(self.call("heartbeat", {"generation": again["generation"], "stats": {}}).json()["stop"])

    def test_a_finished_attempt_stays_finished(self):
        generation = self.call("claim").json()["generation"]
        done = {"generation": generation, "outcome": "done", "error": None, "stats": {}}
        self.assertEqual(self.call("finish", done).status_code, 200)
        self.assertEqual(self.call("claim").status_code, 409)
        self.assertEqual(self.call("sites", {"generation": generation, "sites": [_row(SITES[0])]}).status_code, 409)

    def test_bad_lists_are_refused(self):
        for urls in ([], ["ftp://a.example/"], ["not a url"], ["https://a.example/"] * 0 + [f"https://a{i}.example/" for i in range(501)]):
            reply = self.client.post("/pilot/attempts", json={"urls": urls}, headers=self.admin)
            self.assertIn(reply.status_code, (400, 422))
        same, _ = self.make(["https://a.example/", "http://www.a.example"])
        self.assertEqual(len(self.client.get(f"/pilot/attempts/{same}/sites", headers=self.admin).json()["sites"]), 1)
