"""The made-up sites of the test service, and what the deployed service does and doesn't serve."""

import os
import re
import subprocess
import sys
import unittest
from unittest.mock import patch

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from author_crawler.web import madeup, main  # noqa: E402

SETTINGS = {"BASE_URL": "https://app.test", "DATABASE_URL": "postgresql://nobody@127.0.0.1:1/none",
            "GOOGLE_CLIENT_ID": "client", "GOOGLE_CLIENT_SECRET": "secret", "GOOGLE_CLOUD_PROJECT": "project",
            "COOKIE_SECRET": "c" * 48}


class TestSites(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(madeup.create_app())

    def test_the_author_sites(self):
        page = self.client.get("/fake/1/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("contact", page.text.lower())
        addresses = re.findall(r"[\w.+-]+@[\w.-]+", self.client.get("/fake/1/contact").text)
        self.assertTrue(addresses)
        self.assertTrue(all(a.rstrip(".").endswith(".example") for a in addresses), addresses)
        self.assertEqual({self.client.get(f"/fake/{n}/").status_code for n in range(1, 26) if n % 10}, {200, 404})
        self.assertIn("text/css", self.client.get("/fake/1/style.css").headers["content-type"])

    def test_the_award(self):
        book = self.client.get("/fake/award/book/1/")
        self.assertEqual((book.status_code, self.client.get("/fake/award/book/13/").status_code), (200, 404))

    def test_nothing_else_is_there(self):
        for path in ("/docs", "/redoc", "/openapi.json", "/", "/api/me", "/health"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_it_loads_no_browser_and_no_database(self):
        code = ("import sys, author_crawler.web.madeup; "
                "sys.exit(any(m.split('.')[0] in ('crawl4ai', 'playwright', 'psycopg') for m in sys.modules))")
        self.assertEqual(subprocess.run([sys.executable, "-c", code], env=dict(os.environ, PYTHONPATH="src")).returncode, 0)


class TestDeployed(unittest.TestCase):
    """main.from_env, with settings as deploy/pilot.sh gives them."""

    def client(self, **more):
        settings = {k: v for k, v in os.environ.items()
                    if k not in ("FAKE_AUTHORS_URL", "PILOT_ADMIN_TOKEN", "PILOT_DATABASE_URL", "TASKS_QUEUE")}
        with patch.dict(os.environ, {**settings, **SETTINGS, **more}, clear=True):
            return TestClient(main.from_env(), base_url="https://app.test")

    def test_made_up_sites_only_where_the_setting_is(self):
        for value in ("", "  "):
            self.assertEqual(self.client(FAKE_AUTHORS_URL=value).get("/fake/1/").status_code, 404)
        self.assertEqual(self.client().get("/fake/1/").status_code, 404)
        client = self.client(FAKE_AUTHORS_URL="https://authors.test")
        page = client.get("/fake/1/")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("content-security-policy", page.headers)       # its own pages, not the app's
        self.assertIn("content-security-policy", client.get("/").headers)
        self.assertEqual(client.get("/health").json(), {"ok": True})
        self.assertEqual(client.get("/api/me").status_code, 401)
        for path in ("/fake", "/fakes/1/", "/x/fake/1/"):
            self.assertEqual(client.get(path).status_code, 404, path)

    def test_the_first_pilot_is_gone_even_with_its_old_settings(self):
        client = self.client(FAKE_AUTHORS_URL="https://authors.test", PILOT_ADMIN_TOKEN="a" * 40,
                             PILOT_DATABASE_URL="postgresql://nobody@127.0.0.1:1/none")
        for path in ("/pilot/attempts", "/internal/attempts/x/claim"):
            reply = client.post(path, json={}, headers={"Authorization": "Bearer " + "a" * 40,
                                                        "X-Requested-With": "author-crawler"})
            self.assertIn(reply.status_code, (404, 405), path)
