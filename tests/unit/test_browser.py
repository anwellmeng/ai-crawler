"""How the crawler's browser is started: as always by default, sandboxed and proxied when isolated."""

import unittest

import requests
from crawl4ai.async_configs import BrowserConfig

from author_crawler import browser

PROXY = "http://127.0.0.1:9"
# Both spellings: full Chromium obeys only the first, the headless shell only the second.
ADDED = {"--disable-quic", "--webrtc-ip-handling-policy=disable_non_proxied_udp",
         "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"}


class Fake:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class TestBrowser(unittest.TestCase):
    def setUp(self):
        browser.reset()
        self.addCleanup(browser.reset)

    def test_by_default_nothing_changes(self):
        config = BrowserConfig(verbose=False)
        before = dict(vars(config), extra_args=list(config.extra_args))
        made = browser.open_crawler(Fake, config)
        self.assertEqual(list(made.kwargs), ["config"])
        self.assertIs(made.kwargs["config"], config)
        self.assertEqual({k: vars(config)[k] for k in before}, before)
        session = requests.Session()
        browser.configure_session(session)
        self.assertTrue(session.trust_env)
        self.assertEqual(session.proxies, {})
        self.assertFalse(browser.isolated())

    def test_isolated_launch_is_sandboxed_and_proxied(self):
        browser.isolate(PROXY)
        config = BrowserConfig(verbose=False)
        made = browser.open_crawler(Fake, config)
        manager = made.kwargs["crawler_strategy"].browser_manager
        launch = manager._build_browser_args()
        self.assertIs(launch["chromium_sandbox"], True)
        self.assertFalse([a for a in launch["args"] if "no-sandbox" in a or "disable-setuid-sandbox" in a])
        self.assertEqual(launch["proxy"]["server"], PROXY)
        # Said outright: Playwright's own rule for this can be switched off by an environment variable.
        self.assertEqual(launch["proxy"]["bypass"], "<-loopback>")
        self.assertLessEqual(ADDED, set(launch["args"]))

    def test_isolation_only_changes_the_sandbox_proxy_and_udp(self):
        from crawl4ai.browser_manager import BrowserManager
        plain = BrowserManager(BrowserConfig(verbose=False))._build_browser_args()
        browser.isolate(PROXY)
        made = browser.open_crawler(Fake, BrowserConfig(verbose=False))
        ours = made.kwargs["crawler_strategy"].browser_manager._build_browser_args()
        self.assertEqual(set(plain["args"]) - set(ours["args"]), {"--no-sandbox"})
        self.assertEqual(set(ours["args"]) - set(plain["args"]), ADDED)
        self.assertEqual(set(ours) - set(plain), {"chromium_sandbox", "proxy"})

    def test_two_crawlers_do_not_share_arguments(self):
        browser.isolate(PROXY)
        browser.open_crawler(Fake, BrowserConfig(verbose=False))
        config = BrowserConfig(verbose=False)
        self.assertEqual(config.extra_args, [])
        browser.open_crawler(Fake, config)
        browser.open_crawler(Fake, config)
        self.assertEqual(len(config.extra_args), len(ADDED))

    def test_the_managed_browser_path_is_refused(self):
        browser.isolate(PROXY)
        for config in (BrowserConfig(verbose=False, use_managed_browser=True),
                       BrowserConfig(verbose=False, cdp_url="http://127.0.0.1:9222")):
            with self.assertRaises(RuntimeError):
                browser.open_crawler(Fake, config)

    def test_an_isolated_session_ignores_the_environment(self):
        browser.isolate(PROXY)
        session = requests.Session()
        browser.configure_session(session)
        self.assertFalse(session.trust_env)
        self.assertEqual(session.proxies, {"http": PROXY, "https": PROXY})
