"""Signing in, sessions and Claude keys, end to end against a real Postgres. Google, Anthropic and
Secret Manager are fakes. Skipped without TEST_DATABASE_URL (see docs/WEB.md)."""

import json
import logging
import threading
import unittest
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

from author_crawler.web import api, auth, keys, people  # noqa: E402
from author_crawler.web.store import Store  # noqa: E402
from tests.unit.test_web_store import Base  # noqa: E402

BASE = "https://crawler.example"
SECRET = "c" * 40
KEY = "sk-ant-api03-" + "Zq7" * 20
KEY2 = "sk-ant-api03-" + "Yp4" * 20
ANN, BEN, CAT = "ann@gmail.com", "ben@gmail.com", "cat@gmail.com"


class FakeGoogle:
    """Google's token endpoint and signature check. `account` is who the browser is signed in as."""

    def __init__(self):
        self.account, self.nonce, self.forms, self.status, self.override = {}, None, [], 200, {}

    def http(self):
        def handle(request):
            self.forms.append(parse_qs(request.content.decode()))
            return httpx.Response(self.status, json={"id_token": "signed-token"})
        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    def verify(self, token, audience):
        return {"iss": "https://accounts.google.com", "aud": audience, "nonce": self.nonce, "email_verified": True, **self.account, **self.override}


class FakeSecrets:
    def __init__(self):
        self.kept, self.count, self.fail_add, self.fail_destroy = {}, 0, False, False

    def add(self, slot, key):
        if self.fail_add:
            raise keys.SecretManagerError("adding a version: HTTP 500")
        self.count += 1
        self.kept[(slot, str(self.count))] = key
        return str(self.count)

    def destroy_all(self, slot, keep=None):
        if self.fail_destroy:
            raise keys.SecretManagerError("destroying a version: HTTP 500")
        self.kept = {k: v for k, v in self.kept.items() if k[0] != slot or k[1] == keep}


class CountingStore(Store):
    connections = 0

    def _connect(self):
        self.connections += 1
        return super()._connect()


class WebBase(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        login, password = "test_api_" + uuid.uuid4().hex[:12], uuid.uuid4().hex + "Aa1"
        with psycopg.connect(cls.url, autocommit=True) as conn:
            conn.execute(f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE crawler_app")
        cls.login_url = make_conninfo(**{**conninfo_to_dict(cls.url), "user": login, "password": password})

        def drop():
            with psycopg.connect(cls.url, autocommit=True) as conn:
                conn.execute(f"DROP ROLE {login}")
        cls.addClassCleanup(drop)

    def setUp(self):
        with self.owner() as conn:
            conn.execute("DELETE FROM app.users")
            self.ann = people.add_person(conn, ANN, "Ann")
            self.ben = people.add_person(conn, "  Ben@Gmail.com ", "Ben")
        self.google, self.secrets, self.verdict = FakeGoogle(), FakeSecrets(), "ok"
        self.store = CountingStore(self.login_url)

        async def check(key):
            return self.verdict
        self.app = api.create_app(
            store=self.store, keys=self.secrets, cookie_secret=SECRET, base_url=BASE, check_key=check,
            google=auth.Google("client-id", "client-secret", BASE + "/auth/callback", http=self.google.http(), verify=self.google.verify))
        records = self.records = []

        class Keep(logging.Handler):
            def emit(self, record):
                records.append(self.format(record))
        handler = Keep()
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)

    def browser(self):
        return TestClient(self.app, base_url=BASE, follow_redirects=False, headers={"X-Requested-With": "author-crawler"})

    def sign_in(self, email=ANN, sub=None, browser=None, **claims):
        browser = browser or self.browser()
        started = browser.get("/auth/start")
        asked = {k: v[0] for k, v in parse_qs(urlsplit(started.headers["location"]).query).items()}
        self.google.nonce = asked["nonce"]
        self.google.account = {"sub": sub or "sub-" + email, "email": email, "name": "Google Name", **claims}
        self.reply = browser.get("/auth/callback", params={"state": asked["state"], "code": "one-time-code"})
        return browser

    def status(self, browser):
        return browser.get("/api/me").status_code


class TestSignIn(WebBase):
    def test_an_approved_person_gets_in_and_out(self):
        browser = self.sign_in()
        self.assertEqual(self.reply.headers["location"], "/")
        self.assertEqual(browser.get("/api/me").json(), {"name": "Ann", "email": ANN})
        cookie = next(c for c in self.reply.headers.get_list("set-cookie") if c.startswith("__Host-session="))
        for part in ("Secure", "HttpOnly", "Path=/"):
            self.assertIn(part.lower(), cookie.lower())
        self.assertIn("samesite=lax", cookie.lower())
        saved = dict(browser.cookies)
        self.assertEqual(browser.post("/auth/logout").status_code, 204)
        again = self.browser()
        again.cookies.update(saved)
        self.assertEqual(self.status(again), 401)     # ended at the server, not only in the browser

    def test_who_is_refused(self):
        cases = {
            "a fourth person": dict(email="stranger@gmail.com"),
            "an unverified address": dict(email_verified=False),
            "verified as a string": dict(email_verified="true"),
            "an address Google only relays": dict(email="ann@outlook.example"),
            "another issuer": dict(iss="https://evil.example"),
            "another sign-in's token": dict(nonce="other"),
            "no subject": dict(sub=""),
        }
        for name, claims in cases.items():
            with self.subTest(name):
                browser = self.browser()
                self.google.override = {"sub": claims.pop("sub")} if "sub" in claims else {}
                self.sign_in(browser=browser, **claims)
                self.assertEqual(self.reply.headers["location"], "/?signin=refused")
                self.assertEqual(self.status(browser), 401)
        logged = "\n".join(self.records)
        for private in ("stranger", "outlook.example", ANN, "one-time-code", "signed-token"):
            self.assertNotIn(private, logged)

    def test_an_address_stays_with_the_first_google_account(self):
        self.sign_in(sub="first")
        thief = self.sign_in(sub="second")
        self.assertEqual(self.status(thief), 401)
        renamed = self.sign_in(email="ann.new@gmail.com", sub="first")      # the same account, a new address
        self.assertEqual(self.status(renamed), 200)

    def test_state_and_cookie_must_match(self):
        browser = self.browser()
        browser.get("/auth/start")
        for params in ({"state": "wrong", "code": "x"}, {"code": "x"}, {"error": "access_denied"}):
            reply = browser.get("/auth/callback", params=params)
            self.assertEqual(reply.headers["location"], "/?signin=refused")
        no_cookie = self.browser().get("/auth/callback", params={"state": "a", "code": "b"})
        self.assertEqual(no_cookie.headers["location"], "/?signin=refused")
        self.assertEqual(self.google.forms, [])       # Google was never asked

    def test_pkce_is_sent_and_proved(self):
        browser = self.browser()
        asked = parse_qs(urlsplit(browser.get("/auth/start").headers["location"]).query)
        self.assertEqual(asked["code_challenge_method"], ["S256"])
        self.google.nonce, self.google.account = asked["nonce"][0], {"sub": "s", "email": ANN}
        browser.get("/auth/callback", params={"state": asked["state"][0], "code": "c"})
        self.assertEqual(auth.challenge_for(self.google.forms[-1]["code_verifier"][0]), asked["code_challenge"][0])

    def test_deactivating_ends_access_at_once(self):
        browser = self.sign_in()
        browser.put("/api/key", json={"key": KEY})
        with self.owner() as conn:
            people.set_active(conn, self.ann["id"], False)
        self.assertEqual(self.status(browser), 401)
        self.assertEqual(self.status(self.sign_in()), 401)

    def test_old_sessions_end(self):
        for change in ("expires_at = now()", "last_seen_at = now() - interval '8 days'"):
            with self.subTest(change):
                browser = self.sign_in()
                self.assertEqual(self.status(browser), 200)
                with self.owner() as conn:
                    conn.execute(f"UPDATE app.sessions SET {change}")
                self.assertEqual(self.status(browser), 401)

    def test_signing_in_again_ends_the_session_before(self):
        browser = self.sign_in(ANN)
        before = dict(browser.cookies)
        self.sign_in(BEN, browser=browser)
        self.assertEqual(browser.get("/api/me").json()["email"], BEN)
        old = self.browser()
        old.cookies.update(before)
        self.assertEqual(self.status(old), 401)

    def test_the_database_holds_no_usable_token(self):
        browser = self.sign_in()
        with self.owner() as conn:
            stored = conn.execute("SELECT token_hash FROM app.sessions").fetchone()[0]
        self.assertNotIn(stored, browser.cookies["__Host-session"])
        thief = self.browser()
        thief.cookies.set("__Host-session", stored)
        self.assertEqual(self.status(thief), 401)

    def test_a_made_up_session_never_wakes_the_database(self):
        for value in ("junk", "a.b", "x" * 43 + "." + "y" * 43, ""):
            thief = self.browser()
            thief.cookies.set("__Host-session", value)
            self.assertEqual(self.status(thief), 401)
        self.browser().get("/")
        self.browser().get("/health")
        self.assertEqual(self.store.connections, 0)


class TestPeople(WebBase):
    def test_a_fourth_is_refused_even_when_added_together(self):
        errors = []

        def add(n):
            with self.owner() as conn:
                try:
                    people.add_person(conn, f"extra{n}@gmail.com", "")
                except people.PeopleError as exc:
                    errors.append(exc)
        threads = [threading.Thread(target=add, args=(n,)) for n in range(4)]
        [t.start() for t in threads]
        [t.join(20) for t in threads]
        self.assertEqual(len(errors), 3)
        with self.owner() as conn:
            self.assertEqual(sorted(p["key_slot"] for p in people.people(conn)), [1, 2, 3])
            with self.assertRaises(psycopg.errors.CheckViolation):      # not only in the tool
                conn.execute("INSERT INTO app.users (email) VALUES ('fifth@gmail.com')")

    def test_a_new_person_does_not_inherit_a_key(self):
        self.sign_in().put("/api/key", json={"key": KEY})
        with self.owner() as conn:
            slot = people.set_active(conn, self.ann["id"], False)
            cat = people.add_person(conn, CAT, "Cat")
        self.assertEqual(cat["key_slot"], slot)
        self.assertFalse(self.sign_in(CAT).get("/api/key").json()["configured"])


class TestApi(WebBase):
    def test_changes_need_our_own_page(self):
        browser = self.sign_in()
        good = {"reuse_days": 30, "time_zone": "Europe/London"}
        for name, headers in (("no header", {"X-Requested-With": ""}), ("another site", {"Origin": "https://evil.example"}),
                              ("null origin", {"Origin": "null"}), ("cross-site", {"Sec-Fetch-Site": "cross-site"})):
            with self.subTest(name):
                self.assertEqual(browser.put("/api/settings", json=good, headers=headers).status_code, 403)
        self.assertEqual(browser.get("/api/settings").json(), {"reuse_days": 180, "time_zone": "UTC"})
        self.assertEqual(browser.put("/api/settings", json=good, headers={"Origin": BASE}).status_code, 200)
        self.assertEqual(browser.get("/api/settings").json(), good)

    def test_settings_are_each_persons_own_and_checked(self):
        ann, ben = self.sign_in(ANN), self.sign_in(BEN)
        ann.put("/api/settings", json={"reuse_days": 7, "time_zone": "Asia/Tokyo"})
        self.assertEqual(ben.get("/api/settings").json()["reuse_days"], 180)
        for bad in ({"reuse_days": 0, "time_zone": "UTC"}, {"reuse_days": 3651, "time_zone": "UTC"}, {"reuse_days": True, "time_zone": "UTC"},
                    {"reuse_days": 5, "time_zone": "Moon/Base"}, {"reuse_days": 5, "time_zone": "../etc"}):
            self.assertEqual(ann.put("/api/settings", json=bad).status_code, 422, bad)

    def test_every_api_route_needs_a_session(self):
        for route in self.app.routes:
            for method in getattr(route, "methods", None) or ():
                if route.path.startswith("/api") and method != "HEAD":
                    with self.subTest(f"{method} {route.path}"):
                        self.assertEqual(self.browser().request(method, route.path, json={"key": KEY, "reuse_days": 1, "time_zone": "UTC"}).status_code, 401)

    def test_security_headers_are_on_every_reply(self):
        browser = self.browser()
        for path in ("/", "/api/me", "/auth/start", "/nowhere", "/static/page.js"):
            with self.subTest(path):
                headers = browser.get(path).headers
                self.assertIn("default-src 'none'", headers["content-security-policy"])
                self.assertNotIn("unsafe", headers["content-security-policy"])
                self.assertEqual(headers["x-content-type-options"], "nosniff")
                self.assertIn("max-age", headers["strict-transport-security"])
                if not path.startswith("/static"):
                    self.assertEqual(headers["cache-control"], "no-store")
        for path in ("/docs", "/openapi.json", "/static/../api.py", "/static/%2e%2e/api.py"):
            self.assertEqual(browser.get(path).status_code, 404)

    def test_big_bodies_are_refused(self):
        reply = self.sign_in().put("/api/key", content=json.dumps({"key": "x" * 70_000}), headers={"Content-Type": "application/json"})
        self.assertEqual(reply.status_code, 413)


class TestKeys(WebBase):
    def everything_said(self, *replies):
        return "\n".join([*self.records, *(r.text + str(dict(r.headers)) for r in replies)])

    def test_a_key_is_stored_replaced_and_removed_but_never_shown(self):
        ann, ben = self.sign_in(ANN), self.sign_in(BEN)
        first = ann.put("/api/key", json={"key": f"  {KEY}\n"})
        ben.put("/api/key", json={"key": KEY2})
        slot = self.ann["key_slot"]
        self.assertEqual({k[0]: v for k, v in self.secrets.kept.items()}, {slot: KEY, self.ben["key_slot"]: KEY2})
        self.assertTrue(first.json()["configured"])
        ann.put("/api/key", json={"key": KEY2})
        self.assertEqual([v for k, v in self.secrets.kept.items() if k[0] == slot], [KEY2])
        status, removed = ann.get("/api/key"), ann.delete("/api/key")
        self.assertEqual([k[0] for k in self.secrets.kept], [self.ben["key_slot"]])
        self.assertFalse(removed.json()["configured"])
        self.assertTrue(ben.get("/api/key").json()["configured"])
        said = self.everything_said(first, status, removed)
        for private in (KEY, KEY2, KEY[13:30]):
            self.assertNotIn(private, said)
        with self.owner() as conn:
            self.assertNotIn("sk-ant", str(conn.execute("SELECT * FROM app.key_refs").fetchall()))

    def test_a_bad_key_is_not_stored_or_repeated(self):
        browser, replies = self.sign_in(), []
        for verdict, key, status in (("rejected", KEY, 422), ("unknown", KEY, 503), ("ok", "hunter2-not-a-key", 422),
                                     ("ok", "sk-ant-" + "é" * 30, 422), ("ok", "sk-ant-short", 422), ("ok", "sk-ant-" + "x" * 400, 422)):
            self.verdict = verdict
            replies.append(browser.put("/api/key", json={"key": key}))
            self.assertEqual(replies[-1].status_code, status, key[:12])
        for body in ({"key": [KEY]}, {"kee": KEY}, [KEY], {"key": {"x": KEY}}):
            replies.append(browser.put("/api/key", json=body))
            self.assertEqual(replies[-1].status_code, 422)
        self.assertEqual(self.secrets.kept, {})
        said = self.everything_said(*replies)
        self.assertNotIn(KEY, said)
        self.assertNotIn("hunter2", said)

    def test_a_failure_keeps_the_key_that_worked(self):
        browser = self.sign_in()
        browser.put("/api/key", json={"key": KEY})
        self.secrets.fail_add = True
        failed = browser.put("/api/key", json={"key": KEY2})
        self.assertEqual(failed.status_code, 503)
        self.assertEqual(list(self.secrets.kept.values()), [KEY])
        self.assertTrue(browser.get("/api/key").json()["configured"])
        self.secrets.fail_destroy = True
        self.assertEqual(browser.delete("/api/key").status_code, 503)
        self.assertTrue(browser.get("/api/key").json()["configured"])      # still there, and still said to be
        self.assertNotIn(KEY, self.everything_said(failed))


class TestKeyHelpers(unittest.IsolatedAsyncioTestCase):
    async def test_the_free_check(self):
        for status, verdict in ((200, "ok"), (401, "rejected"), (403, "rejected"), (429, "unknown"), (500, "unknown")):
            seen = []

            def handle(request, status=status):
                seen.append(request)
                return httpx.Response(status, json={})
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
                self.assertEqual(await keys.check_key(KEY, http), verdict)
            self.assertEqual((seen[0].method, seen[0].url.host), ("GET", "api.anthropic.com"))
            self.assertNotIn(KEY, str(seen[0].url))

    def test_secret_manager_errors_never_hold_the_key(self):
        class Session:
            def request(self, method, url, **options):
                raise RuntimeError(f"failed: {options}")
        with self.assertRaises(keys.SecretManagerError) as caught:
            keys.SecretManager("p", session=Session()).add(1, KEY)
        chain, text = caught.exception, ""
        while chain:
            text += repr(chain)
            chain = chain.__cause__ or chain.__context__
        self.assertNotIn(KEY, text)
        self.assertNotIn("c2stYW50", text)      # nor base64 of it

    def test_there_is_no_way_to_read_a_key(self):
        self.assertEqual({n for n in dir(keys.SecretManager) if not n.startswith("_")}, {"add", "destroy_all"})
