import os
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler.diagnostics import redact


class TestRedact(unittest.TestCase):
    def test_nothing_in_nothing_out(self):
        self.assertEqual(redact(None), "")
        self.assertEqual(redact(""), "")

    def test_keys(self):
        self.assertEqual(redact("bad sk-ant-api03-AbC_d-123 here"), "bad [key] here")

    def test_the_key_in_the_environment_even_in_another_shape(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "made-up-secret-value"}):
            self.assertEqual(redact("x made-up-secret-value y"), "x [key] y")

    def test_short_environment_value_is_not_treated_as_a_key(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "abc"}):
            self.assertEqual(redact("abc def"), "abc def")

    def test_addresses_in_all_spellings(self):
        text = "a jo@example.com b jo%40example.com c jo&#64;example.com d Jo.Doe+x@mail.example.co.uk"
        self.assertEqual(redact(text), "a [email] b [email] c [email] d [email]")

    def test_home_folders(self):
        home = str(Path.home())
        self.assertEqual(redact(f"open {home}/data/x.db"), "open ~/data/x.db")
        self.assertEqual(redact("/Users/jo/x and /home/sam/y"), "/Users/[user]/x and /home/[user]/y")
        self.assertEqual(redact(r"C:\Users\jo\x"), r"C:\Users\[user]\x")
