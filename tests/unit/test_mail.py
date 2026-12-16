import unittest
from types import SimpleNamespace
from unittest.mock import patch

import dns.exception
import dns.name
import dns.resolver

from author_crawler import mail


def _mx(*hosts):
    return [SimpleNamespace(exchange=dns.name.from_text(h)) for h in hosts]


class TestCheckDomains(unittest.TestCase):
    def _check(self, answers):
        """answers: domain -> MX hosts, an exception, or a list of those (one per try)."""
        self.asked = []

        def resolve(name, kind, **_):
            self.asked.append((name, kind))
            answer = answers[name.rstrip(".")]
            if isinstance(answer, list):
                answer = answer.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with patch.object(mail.dns.resolver, "resolve", resolve):
            return mail.check_domains(set(answers))

    def test_reports_only_problem_domains(self):
        self.assertEqual(self._check({
            "good.test": tuple(_mx("mx.good.test.")),
            "gone.test": dns.resolver.NXDOMAIN(),
            "web-only.test": dns.resolver.NoAnswer(),
            "refuses.test": tuple(_mx(".")),
        }), {
            "gone.test": "domain does not exist",
            "web-only.test": "no mail server",
            "refuses.test": "does not accept mail",
        })

    def test_a_failed_lookup_is_tried_again(self):
        good = tuple(_mx("mx.slow.test."))
        self.assertEqual(self._check({"slow.test": [dns.exception.Timeout(), good]}), {})

    def test_no_answer_twice_is_not_called_dead(self):
        for error in (dns.exception.Timeout(), dns.resolver.NoNameservers(),
                      dns.resolver.NoResolverConfiguration(), UnicodeError("bad name")):
            with self.subTest(type(error).__name__):
                self.assertEqual(self._check({"x.test": error}), {"x.test": "could not be checked"})
                self.assertEqual(len(self.asked), 2)

    def test_asks_for_the_absolute_name(self):
        self._check({"gone.test": dns.resolver.NXDOMAIN()})
        self.assertEqual(self.asked, [("gone.test.", "MX")])

    def test_nothing_to_check(self):
        self.assertEqual(mail.check_domains(set()), {})


if __name__ == "__main__":
    unittest.main()
