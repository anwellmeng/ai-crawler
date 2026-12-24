"""How pages are reached: the one place that switches isolation on.

Normally pages are fetched exactly as before. A hosted worker calls `isolate()`
once at start, with the address of its filtering proxy (`web/netguard.py`); from
then on every page load, in the browser and in `requests`, goes through that
proxy, and Chromium runs with its sandbox on. There is deliberately no
environment variable or flag for this: the code that opens untrusted pages
decides, and nothing outside can turn the protection off.
"""

from __future__ import annotations

_proxy: str | None = None

# QUIC (UDP) and WebRTC would reach the network around the proxy. Measured in the
# container: full Chromium obeys only --webrtc-ip-handling-policy, the headless
# shell only the --force- form, so both are given.
_NO_BYPASS_ARGS = (
    "--disable-quic",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
)


def isolate(proxy: str) -> None:
    """Send this process's page traffic through `proxy` (e.g. "http://127.0.0.1:8899")."""
    global _proxy
    if not proxy:
        raise ValueError("isolate() needs a proxy address")
    _proxy = proxy


def reset() -> None:
    """Back to normal mode. For tests."""
    global _proxy
    _proxy = None


def isolated() -> bool:
    return _proxy is not None


def open_crawler(cls, config):
    """`cls(config=config)` as always, or in isolated mode a crawler that uses
    the proxy and launches Chromium with its sandbox."""
    if _proxy is None:
        return cls(config=config)
    if config.cdp_url or config.use_managed_browser or config.use_persistent_context:
        # crawl4ai's managed-browser path starts Chrome itself, with --no-sandbox.
        raise RuntimeError("isolated mode does not allow a managed or CDP browser")
    from crawl4ai.async_crawler_strategy import AsyncPlaywrightCrawlerStrategy
    from crawl4ai.async_logger import AsyncLogger
    from crawl4ai.browser_manager import BrowserManager
    from playwright.async_api import ProxySettings

    class SandboxedBrowserManager(BrowserManager):
        def _build_browser_args(self) -> dict:
            browser_args = super()._build_browser_args()
            browser_args["args"] = [
                a for a in browser_args["args"]
                if a not in ("--no-sandbox", "--disable-setuid-sandbox")
            ]
            browser_args["chromium_sandbox"] = True
            # Loopback goes through the proxy too. Playwright does this itself
            # unless PLAYWRIGHT_DISABLE_FORCED_CHROMIUM_PROXIED_LOOPBACK is set,
            # so say it here rather than depend on the environment.
            if browser_args.get("proxy") is not None:
                browser_args["proxy"] = ProxySettings(
                    server=_proxy, bypass="<-loopback>")
            return browser_args

        async def start(self):
            await super().start()
            # crawl4ai's contexts carry the proxy without a bypass; same reason.
            real_new_context = self.browser.new_context

            async def new_context(**settings):
                if settings.get("proxy"):
                    settings["proxy"] = {**settings["proxy"], "bypass": "<-loopback>"}
                return await real_new_context(**settings)

            self.browser.new_context = new_context

    config.proxy = _proxy
    # A new list: the default may be shared.
    config.extra_args = list(config.extra_args or []) + [
        a for a in _NO_BYPASS_ARGS if a not in (config.extra_args or [])
    ]
    logger = AsyncLogger(verbose=False)
    strategy = AsyncPlaywrightCrawlerStrategy(browser_config=config, logger=logger)
    strategy.browser_manager = SandboxedBrowserManager(
        browser_config=config, logger=logger, use_undetected=False
    )
    return cls(config=config, crawler_strategy=strategy, logger=logger)


def configure_session(session) -> None:
    """Route a requests.Session through the proxy. Nothing to do in normal mode."""
    if _proxy is None:
        return
    session.proxies = {"http": _proxy, "https": _proxy}
    session.trust_env = False
