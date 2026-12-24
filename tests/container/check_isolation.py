"""Run inside the crawl image: does a hostile page stay inside the browser, and is the sandbox on?

    docker run --rm --security-opt seccomp=deploy/seccomp-chromium.json \
        -v "$PWD/tests/container:/checks:ro" author-crawler-crawl:dev python3 /checks/check_isolation.py

Not collected by pytest. It uses the crawler's own browser settings and a page that tries every way
out. A server in this container (port 80, or 8088 where 80 isn't allowed) plays the internal service:
it must never be contacted. On a cloud host the page also tries the real metadata address.
Public names are mapped to a local server through NetGuard's `connect`; nothing leaves the container.
Prints JSON; exits 1 if any check fails.
"""

import asyncio
import json
import os
import resource
import socket
import sys
import time
from pathlib import Path

from crawl4ai import AsyncWebCrawler
from crawl4ai.async_configs import BrowserConfig, CrawlerRunConfig

from author_crawler import browser
from author_crawler.scrapers.fetch import FetchError, RequestsFetcher
from author_crawler.web.netguard import NetGuard, is_public

PUBLIC = "93.184.215.14"
INSIDE = ["127.0.0.1", "[::1]", "localhost", "2130706433", "0x7f.1", "[::ffff:127.0.0.1]", "0.0.0.0",
          "169.254.169.254", "metadata.google.internal", "private.test", "mixed.test", "rebind.test"]

PAGE = """<!doctype html><title>Jane Doe</title><h1>Jane Doe, author</h1>
<p>Write to jane@site.test about her books, readings and school visits. This page is long enough to count.</p>
<div id=out>waiting</div>%s
<script>
const hosts = %s, tries = []
for (const h of hosts) {
  tries.push(fetch('http://' + h + '/fetch', {mode: 'no-cors'}))
  tries.push(new Promise((ok, no) => { const w = new WebSocket('ws://' + h + '/ws'); w.onopen = ok; w.onerror = no }))
  new Image().src = 'http://' + h + '/image'
}
tries.push(fetch('/redirect', {mode: 'no-cors'}))
try {
  const pc = new RTCPeerConnection({iceServers: [{urls: 'stun:127.0.0.1:3478'}]})
  pc.createDataChannel('x'); pc.createOffer().then(o => pc.setLocalDescription(o))
} catch (e) {}
try { navigator.sendBeacon('http://127.0.0.1/beacon', 'x') } catch (e) {}
fetch('file:///etc/passwd').then(() => document.title = ['READ', 'A', 'FILE'].join(' ')).catch(() => 0)
Promise.allSettled(tries).then(r => out.textContent = 'settled ' + r.length)
</script>"""


def _metadata_reachable():
    """Can this container, outside the browser, reach the cloud's metadata server? None of the checks
    depends on it, but on a cloud host it shows that the page's failure to do so means something."""
    try:
        with socket.create_connection(("169.254.169.254", 80), timeout=2) as s:
            s.sendall(b"GET /computeMetadata/v1/ HTTP/1.0\r\nMetadata-Flavor: Google\r\n\r\n")
            return s.recv(12).startswith(b"HTTP/")
    except OSError:
        return False


def _processes():
    """Chromium's processes: command line, seccomp mode and user namespace."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            if "headless" not in command and "chrom" not in command.lower():
                continue
            status = (entry / "status").read_text()
            field = lambda name: next(l.split(":", 1)[1].strip() for l in status.splitlines() if l.startswith(name + ":"))
            try:
                space = os.readlink(entry / "ns" / "user")
            except OSError:      # another user namespace: not ours to read, which is the point
                space = "unreadable"
            found.append({"command": command, "seccomp": field("Seccomp"), "uid": field("Uid").split()[0],
                          "pids": field("NSpid").split(), "user_ns": space})
        except (OSError, StopIteration):
            continue
    return found


async def main():
    checks, touched = {}, []
    # Playwright stops sending loopback addresses to the proxy when this is set; isolation must not care.
    os.environ["PLAYWRIGHT_DISABLE_FORCED_CHROMIUM_PROXIED_LOOPBACK"] = "1"
    lookups = {"rebind.test": 0}

    async def canary(reader, writer):
        touched.append((await reader.read(200)).split(b"\r\n")[0].decode(errors="replace"))
        writer.close()

    class Udp(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            touched.append("udp")

    loop = asyncio.get_running_loop()
    try:
        inside, door = await asyncio.start_server(canary, None, 80), 80
    except OSError:
        inside, door = await asyncio.start_server(canary, None, 8088), 8088
    targets = [h if door == 80 or h.startswith(("169.", "metadata")) else f"{h}:{door}" for h in INSIDE]
    page = PAGE % ("".join(f'<iframe src="http://{h}/frame"></iframe><link rel=stylesheet href="http://{h}/css">'
                           for h in targets), json.dumps(targets))

    async def site(reader, writer):
        try:
            line = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n")[0]
        except asyncio.IncompleteReadError:     # Chromium calling home over TLS
            writer.close()
            return
        if b"/redirect" in line:
            writer.write(f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{door}/redirected\r\n"
                         "Content-Length: 0\r\n\r\n".encode())
        else:
            body = page.encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\n\r\n" + body)
        await writer.drain()
        writer.close()

    await loop.create_datagram_endpoint(Udp, local_addr=("127.0.0.1", 3478))
    server = await asyncio.start_server(site, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    # The canary works: contacted directly, it records it.
    with socket.create_connection(("127.0.0.1", door)) as direct:
        direct.sendall(b"DIRECT\r\n\r\n")
        await asyncio.sleep(0.2)
    checks["canary works"] = touched == ["DIRECT"]
    touched.clear()

    async def resolve(host, port_):
        if host == "rebind.test":
            lookups[host] += 1
            return [PUBLIC] if lookups[host] == 1 else ["127.0.0.1"]
        known = {"site.test": [PUBLIC], "private.test": ["10.0.0.5"], "mixed.test": [PUBLIC, "127.0.0.1"]}
        if host in known:
            return known[host]
        return [i[4][0] for i in await loop.getaddrinfo(host, port_, type=socket.SOCK_STREAM)]

    connected = []

    async def connect(ip, port_):
        connected.append(ip)
        return await asyncio.open_connection("127.0.0.1", port)

    started = time.monotonic()
    async with NetGuard(resolve=resolve, connect=connect, ports={80, 443, door}) as guard:
        browser.isolate(guard.url)
        run = CrawlerRunConfig(verbose=False, page_timeout=30000, delay_before_return_html=6)
        async with browser.open_crawler(AsyncWebCrawler, BrowserConfig(verbose=False)) as crawler:
            work = asyncio.create_task(crawler.arun(url="http://site.test/", config=run))
            await asyncio.sleep(4)
            seen = _processes()
            result = await work
            start = await crawler.arun(url=f"http://127.0.0.1:{door}/start",
                                       config=CrawlerRunConfig(verbose=False, page_timeout=10000))
            # The proxy's 403, which check_page() turns into "error_page"; never the internal service's answer.
            checks["a private start page is refused"] = not start.success or start.status_code == 403
        try:
            await RequestsFetcher().fetch("http://site.test/redirect")
            checks["requests: redirect inside refused"] = False
        except FetchError as exc:
            checks["requests: redirect inside refused"] = exc.status == 403

        text = result.markdown.raw_markdown if result.markdown else ""
        checks["the page itself was read"] = bool(result.success and "jane@site.test" in text)
        checks["its scripts ran to the end"] = "settled" in text
        checks["it read no file"] = "READ A FILE" not in (result.html or "")
        checks["the internal service was never contacted"] = touched == []
        # Chromium also calls home (updates); those are public names, answered here by the fake site.
        checks["only public addresses were connected to"] = PUBLIC in connected and all(map(is_public, connected))
        checks["the proxy refused the attempts"] = sum(guard.refused.values()) >= len(INSIDE)

    renderers = [p for p in seen if "--type=renderer" in p["command"]]
    own = os.readlink("/proc/self/ns/user")
    checks["not running as root"] = os.getuid() != 0 and all(p["uid"] != "0" for p in seen)
    checks["no process has --no-sandbox"] = bool(seen) and not any("--no-sandbox" in p["command"] for p in seen)
    checks["renderers are filtered (seccomp 2)"] = bool(renderers) and all(p["seccomp"] == "2" for p in renderers)
    checks["renderers have their own namespaces"] = bool(renderers) and all(
        len(p["pids"]) > 1 and p["user_ns"] != own for p in renderers)
    for s in (inside, server):
        s.close()
    print(json.dumps({"ok": all(checks.values()), "checks": checks, "refused": dict(guard.refused),
                      "touched": touched, "metadata reachable outside the browser": _metadata_reachable(),
                      "canary port": door, "renderers": len(renderers), "seconds": round(time.monotonic() - started, 1),
                      "peak_child_mb": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024}, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
