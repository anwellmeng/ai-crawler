import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import anthropic
import brotli
import httpx2

from author_crawler import analyze, db
from author_crawler.emails import page_marker
from tests.fakes import create_of, fake_anthropic, message, reply

TEST_URL = "https://janedoe.test"
CONTACT_URL = "https://janedoe.test/contact"
GOOD_REPLY = reply([("jane@janedoe.test", "author")], [CONTACT_URL])
# Realistic length, so it reaches the LLM (> _MIN_USEFUL_TOKENS=20)
PAGE = (
    "Welcome to my author website. I write literary fiction and non-fiction. "
    "For speaking engagements and media inquiries, email me at jane@janedoe.test. "
    "My agent is sam@agency.test. "
    f"You can also fill in the [contact form]({CONTACT_URL})."
)
LONG_PAGE = "word " * 70_000  # over LLM_TOKEN_LIMIT; "word " is about 1 token

SPEND_LIMITS = (anthropic.EnforcedSpendLimitReachedError, anthropic.ContractSpendLimitReachedError)


def status_error(status, headers=None, cls=None):
    response = httpx2.Response(status, headers=headers, request=httpx2.Request("POST", "https://x"))
    cls = cls or {
        400: anthropic.BadRequestError, 401: anthropic.AuthenticationError,
        402: anthropic.PaymentRequiredError, 403: anthropic.PermissionDeniedError,
        404: anthropic.NotFoundError, 429: anthropic.RateLimitError, 529: anthropic.OverloadedError,
    }[status]
    return cls(f"status {status}", response=response, body=None)


class _AnalyzeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        for p in (patch.object(db, "DB_PATH", Path(self._tmp.name) / "test.db"),
                  patch.object(analyze.asyncio, "sleep", new=AsyncMock())):
            p.start()
            self.addCleanup(p.stop)
        db.init_db()

    def _insert(self, url=TEST_URL, markdown=PAGE, analyze_status="pending", crawl_status="crawled"):
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO authors (url, crawl_status, markdown, analyze_status) VALUES (?, ?, ?, ?)",
                (url, crawl_status, markdown, analyze_status),
            )

    def _row(self, url=TEST_URL):
        with db.get_conn() as conn:
            return conn.execute("SELECT * FROM authors WHERE url = ?", (url,)).fetchone()

    def _run(self, fake, **kwargs):
        with patch.object(analyze, "AsyncAnthropic", fake):
            return asyncio.run(analyze.analyze(**kwargs))


class TestProgressScopeAndCost(_AnalyzeCase):
    def _insert_batch(self, url, batch_id):
        self._insert(url)
        with db.get_conn() as conn:
            conn.execute("UPDATE authors SET batch_id = ? WHERE url = ?", (batch_id, url))

    def test_progress_and_batch_scope(self):
        self._insert_batch("https://a.test/", 1)
        self._insert_batch("https://b.test/", 1)
        self._insert_batch("https://c.test/", 2)
        calls = []
        self.assertEqual(self._run(fake_anthropic(GOOD_REPLY), on_progress=lambda *a: calls.append(a), batch_id=1), 0)
        self.assertEqual(calls, [("analyze", 0, 2), ("analyze", 1, 2), ("analyze", 2, 2)])
        self.assertEqual(self._row("https://c.test/")["analyze_status"], "pending")

    def test_no_arguments_prints_exactly_what_it_did(self):
        self._insert()
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            self._run(fake_anthropic(GOOD_REPLY))
        self.assertEqual(out.getvalue().splitlines(), [
            "Analyzing 1 author(s) (concurrency=10)...", "Analyze complete: 1 done, 0 failed, 0 skipped."])

    def test_tokens_of_every_reply_are_counted_including_refused_ones(self):
        from types import SimpleNamespace
        usage_of = lambda i, o: SimpleNamespace(input_tokens=i, output_tokens=o)
        good = message(GOOD_REPLY)
        good.usage = usage_of(1_000, 200)
        refused = message(None, stop_reason="refusal", category="cyber")
        refused.usage = usage_of(500, 0)
        cut = message('{"page_status": "ok"', stop_reason="max_tokens")
        cut.usage = usage_of(700, 4_000)
        replies = iter([good, refused, cut])
        for n in range(3):
            self._insert(f"https://{n}.test/")
        used = analyze.Usage()
        fake = fake_anthropic(side_effect=lambda **_: next(replies))
        self._run(fake, usage=used)
        self.assertEqual((used.input_tokens, used.output_tokens), (2_200, 4_200))
        self.assertAlmostEqual(used.cost, 2_200 * 0.10 / 1e6 + 4_200 * 0.50 / 1e6)

    def test_a_reply_without_usage_counts_nothing(self):
        self._insert()
        used = analyze.Usage()
        self._run(fake_anthropic(GOOD_REPLY), usage=used)
        self.assertEqual((used.input_tokens, used.output_tokens), (0, 0))


class TestTokenHelpers(unittest.TestCase):
    def test_truncate_shortens_long_text(self):
        self.assertLessEqual(analyze._token_count(analyze._truncate(LONG_PAGE, 10)), 10)

    def test_truncate_noop_when_short(self):
        self.assertEqual(analyze._truncate("hello world", 1000), "hello world")


class TestAnalyze(_AnalyzeCase):
    def test_too_little_text_is_skipped_without_a_call(self):
        self._insert("https://empty.test", markdown="")
        self._insert("https://short.test", markdown="hi")
        fake = fake_anthropic(GOOD_REPLY)
        self._run(fake)
        self.assertEqual(self._row("https://empty.test")["analyze_status"], "skipped")
        self.assertEqual(self._row("https://short.test")["analyze_status"], "skipped")
        create_of(fake).assert_not_called()

    def test_stores_emails_by_type(self):
        self._insert()
        self._run(fake_anthropic(reply(
            [("jane@janedoe.test", "author"), ("sam@agency.test", "agent"), ("jan@janedoe.test", "author")],
            [CONTACT_URL, "https://janedoe.test/invented"],
        )))
        row = self._row()
        self.assertEqual(row["analyze_status"], "done")
        self.assertEqual(row["author_emails"], "jane@janedoe.test")
        self.assertEqual(row["rep_emails"], "sam@agency.test")
        self.assertEqual(row["check_emails"], "jan@janedoe.test")  # not on the page
        self.assertEqual(row["contact_links"], CONTACT_URL)
        self.assertEqual(row["page_status"], "ok")

    def test_nothing_found_is_empty_not_null(self):
        # Export tells "found nothing" from "never analyzed" by this.
        self._insert()
        self._run(fake_anthropic(reply()))
        row = self._row()
        for column in ("author_emails", "rep_emails", "check_emails", "contact_links"):
            self.assertEqual(row[column], "")

    def test_stores_page_status_and_contact_page(self):
        self._insert()
        self._run(fake_anthropic(reply(page_status="contact_page_missing", contact_page_url=CONTACT_URL)))
        row = self._row()
        self.assertEqual(row["page_status"], "contact_page_missing")
        self.assertEqual(row["contact_page_url"], CONTACT_URL)

    def test_stores_the_page_each_email_came_from(self):
        self._insert(markdown=f"<!-- page: {TEST_URL} -->\n{'Books. ' * 30}\n\n<!-- page: {CONTACT_URL} -->\n{PAGE}")
        self._run(fake_anthropic(GOOD_REPLY))
        self.assertEqual(self._row()["email_pages"], CONTACT_URL)

    def test_unusable_replies_fail_the_row(self):
        cases = {
            "not json": (message("not json"), "invalid response"),
            "empty": (message(None), "empty model response"),
            "refused": (message(None, "refusal", "general_harms"), "general_harms"),
            "cut off": (message(GOOD_REPLY[:30], "max_tokens"), "max_tokens"),
        }
        for name, (msg, expected) in cases.items():
            with self.subTest(name):
                url = f"https://{name.replace(' ', '')}.test"
                self._insert(url)
                self._run(fake_anthropic(message_=msg))
                row = self._row(url)
                self.assertEqual(row["analyze_status"], "failed")
                self.assertIn(expected, row["analyze_error"])

    def test_failure_keeps_earlier_results(self):
        self._insert()
        with db.get_conn() as conn:
            conn.execute("UPDATE authors SET author_emails = 'jane@janedoe.test'")
        self._run(fake_anthropic(raises=RuntimeError("down")))
        row = self._row()
        self.assertEqual((row["analyze_status"], row["author_emails"]), ("failed", "jane@janedoe.test"))

    def test_truncates_before_sending_but_checks_the_whole_page(self):
        self._insert(markdown=LONG_PAGE + " jane@janedoe.test")
        fake = fake_anthropic(GOOD_REPLY)
        self._run(fake)
        sent = create_of(fake).call_args.kwargs["messages"][0]["content"]
        self.assertLessEqual(analyze._token_count(sent), analyze.LLM_TOKEN_LIMIT)
        self.assertEqual(self._row()["author_emails"], "jane@janedoe.test")

    def test_only_takes_pending_crawled_rows(self):
        self._insert("https://done.test", analyze_status="done")
        self._insert("https://uncrawled.test", crawl_status="failed")
        fake = fake_anthropic(GOOD_REPLY)
        self.assertEqual(self._run(fake), 0)
        create_of(fake).assert_not_called()


class TestFailureHandling(_AnalyzeCase):
    def _run_three(self, **fake_kwargs):
        for n in range(3):
            self._insert(f"https://{n}.test")
        fake = fake_anthropic(GOOD_REPLY, **fake_kwargs)
        code = self._run(fake, concurrency=1)
        return code, [self._row(f"https://{n}.test")["analyze_status"] for n in range(3)], create_of(fake)

    def test_errors_that_hit_every_row_stop_the_stage(self):
        for status in (401, 402, 404):
            with self.subTest(status):
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM authors")
                code, statuses, create = self._run_three(raises=status_error(status))
                self.assertEqual((code, statuses), (analyze.ABORTED, ["pending"] * 3))
                self.assertEqual(create.call_count, 1)

    def test_spend_cap_stops_without_retrying(self):
        for cls in SPEND_LIMITS:
            with self.subTest(cls.__name__):
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM authors")
                code, statuses, create = self._run_three(raises=status_error(429, cls=cls))
                self.assertEqual((code, statuses), (analyze.ABORTED, ["pending"] * 3))
                self.assertEqual(create.call_count, 1)

    def test_your_own_spend_limit_is_a_400_and_stops_the_stage(self):
        # Every request fails, including the known-good one sent to find out.
        for status in (400, 403):
            with self.subTest(status):
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM authors")
                code, statuses, create = self._run_three(raises=status_error(status))
                self.assertEqual((code, statuses), (analyze.ABORTED, ["pending"] * 3))
                self.assertEqual(create.call_count, 2)

    def test_a_400_caused_by_one_page_fails_only_that_row(self):
        async def create(**kwargs):
            if "BADPAGE" in kwargs["messages"][0]["content"]:
                raise status_error(400)
            return message(GOOD_REPLY)

        self._insert("https://bad.test", markdown=PAGE + "BADPAGE")
        self._insert("https://good.test")
        code = self._run(fake_anthropic(side_effect=create), concurrency=1)
        self.assertEqual(code, 0)
        self.assertEqual(self._row("https://bad.test")["analyze_status"], "failed")
        self.assertEqual(self._row("https://good.test")["analyze_status"], "done")

    def test_missing_key_counts_as_stopped_early(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            code, statuses, create = self._run_three()
        self.assertEqual((code, statuses), (analyze.ABORTED, ["pending"] * 3))

    def test_the_client_is_closed_however_the_stage_ends(self):
        # Left open, every run leaves "Event loop is closed" tracebacks in the log.
        for error in (None, status_error(401), KeyboardInterrupt()):
            with self.subTest(repr(error)):
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM authors")
                self._insert()
                fake = fake_anthropic(GOOD_REPLY, raises=error)
                try:
                    self._run(fake)
                except KeyboardInterrupt:
                    pass
                fake.return_value.close.assert_awaited_once()

    def test_rate_limit_gets_six_attempts_per_row(self):
        code, statuses, create = self._run_three(raises=status_error(429))
        self.assertEqual((code, statuses), (1, ["failed"] * 3))
        self.assertEqual(create.call_count, 18)

    def test_overload_is_retried_until_it_works(self):
        self._insert()
        fake = fake_anthropic(side_effect=[status_error(529), status_error(529), message(GOOD_REPLY)])
        self._run(fake)
        self.assertEqual(self._row()["analyze_status"], "done")

    def test_retry_delay_honors_retry_after_up_to_the_cap(self):
        self.assertGreaterEqual(analyze._retry_delay(status_error(429, {"retry-after": "7"}), 0), 7)
        self.assertLessEqual(analyze._retry_delay(status_error(429, {"retry-after": "900"}), 0), 60.5)


class TestCheckLlm(_AnalyzeCase):
    def _check(self, **kwargs):
        fake = fake_anthropic(GOOD_REPLY, **kwargs)
        with patch.object(analyze, "AsyncAnthropic", fake):
            return asyncio.run(analyze.check_llm()), create_of(fake)

    def test_sends_the_real_request_shape(self):
        problem, create = self._check()
        self.assertIsNone(problem)
        self.assertEqual(create.call_args.kwargs.keys(), analyze.build_request("x").keys())

    def test_bad_key_and_spend_limits_are_reported(self):
        self.assertIn("401", self._check(raises=status_error(401))[0])
        for cls in SPEND_LIMITS:
            self.assertIsNotNone(self._check(raises=status_error(429, cls=cls))[0])

    def test_the_client_is_closed(self):
        fake = fake_anthropic(GOOD_REPLY)
        with patch.object(analyze, "AsyncAnthropic", fake):
            asyncio.run(analyze.check_llm())
        fake.return_value.close.assert_awaited_once()

    def test_rate_limit_is_not_a_problem(self):
        self.assertIsNone(self._check(raises=status_error(429))[0])

    def test_missing_key_is_reported(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            problem, create = self._check()
        self.assertIn("ANTHROPIC_API_KEY", problem)
        create.assert_not_called()


class TestRequest(unittest.TestCase):
    def _objects(self, schema):
        if isinstance(schema, dict):
            if schema.get("type") == "object":
                yield schema
            for value in schema.values():
                yield from self._objects(value)

    def test_schema_meets_the_api_rules(self):
        # The API rejects objects without additionalProperties: false, and
        # optional properties would let the model leave a field out.
        schema = analyze.build_request("x")["output_config"]["format"]["schema"]
        found = list(self._objects(schema))
        self.assertEqual(len(found), 2)
        for obj in found:
            self.assertIs(obj["additionalProperties"], False)
            self.assertEqual(set(obj["required"]), set(obj["properties"]))

    def test_prompt_explains_the_page_markers(self):
        self.assertIn(page_marker("URL").strip(), analyze.build_request("x")["system"])

    def test_sends_nothing_haiku_rejects(self):
        request = analyze.build_request("x")
        self.assertFalse({"temperature", "top_p", "top_k", "response_format", "extra_body"} & request.keys())

    def test_compressed_replies_can_be_read(self):
        # brotli < 1.2 makes every API call fail as a "Connection error".
        response = httpx2.Response(200, headers={"content-encoding": "br"}, content=brotli.compress(b"ok"))
        self.assertEqual(response.text, "ok")

    def test_empty_base_url_means_the_default(self):
        with patch.dict(os.environ, {"ANTHROPIC_BASE_URL": ""}):
            self.assertIn("api.anthropic.com", str(analyze.make_client().base_url))

    def test_client_leaves_retries_to_us(self):
        self.assertEqual(analyze.make_client().max_retries, 0)


class TestParseResponse(unittest.TestCase):
    def test_enum_values_are_compared_without_case(self):
        result = analyze._parse_response(
            reply([("a@b.test", "Author"), ("c@d.test", "editor")], page_status="Blocked"))
        self.assertEqual(result.emails, [("a@b.test", "author"), ("c@d.test", "other")])
        self.assertEqual(result.page_status, "blocked")

    def test_garbage_raises(self):
        with self.assertRaises(json.JSONDecodeError):
            analyze._parse_response("not json at all")


if __name__ == "__main__":
    unittest.main()
