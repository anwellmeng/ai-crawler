"""The filtering proxy an isolated worker's page traffic goes through. Offline: fake public
addresses are mapped to servers on this machine by the `connect` argument."""

import asyncio
import unittest

import requests

from author_crawler.web.netguard import NetGuard, is_public

PUBLIC = "93.184.215.14"
OTHER = "93.184.215.15"


async def _serve(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


class Net:
    """Fake names and addresses. `names` maps a host to the answers it gives, one list per lookup."""

    def __init__(self, names, ports):
        self.names = {k: list(v) for k, v in names.items()}
        self.ports = ports          # (address, port) -> local port
        self.lookups, self.connects = [], []

    async def resolve(self, host, port):
        self.lookups.append(host)
        answers = self.names[host]
        return answers.pop(0) if len(answers) > 1 else answers[0]

    async def connect(self, ip, port):
        self.connects.append((ip, port))
        return await asyncio.open_connection("127.0.0.1", self.ports[(ip, port)])


async def _raw(guard, data, *, eof=False, timeout=5):
    host, port = guard.url.removeprefix("http://").split(":")
    reader, writer = await asyncio.open_connection(host, int(port))
    writer.write(data)
    await writer.drain()
    if eof:
        writer.write_eof()
    try:
        return await asyncio.wait_for(reader.read(), timeout)
    finally:
        writer.close()


def _status(reply):
    return int(reply.split(b" ", 2)[1])


class TestIsPublic(unittest.TestCase):
    def test_private_and_special_addresses_are_refused(self):
        for address in (
            "127.0.0.1", "127.8.9.1", "0.0.0.0", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
            "100.64.0.1", "192.0.2.1", "198.18.0.1", "224.0.0.1", "239.1.1.1", "240.0.0.1", "255.255.255.255",
            "::", "::1", "fe80::1", "fe80::1%eth0", "fc00::1", "fd00:ec2::254", "ff02::1", "2001:db8::1",
            "::ffff:169.254.169.254", "::ffff:10.0.0.1", "::127.0.0.1", "2002:7f00:1::", "2002:a9fe:a9fe::1",
            "64:ff9b::a9fe:a9fe", "64:ff9b::7f00:1", "64:ff9b:1::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
            "", "not-an-address", "2130706433",
        ):
            with self.subTest(address):
                self.assertFalse(is_public(address))

    def test_public_addresses_are_allowed(self):
        for address in (PUBLIC, "8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"):
            with self.subTest(address):
                self.assertTrue(is_public(address))


class TestNetGuard(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []

        async def site(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            self.seen.append(head)
            if b"/hop" in head.split(b"\r\n")[0]:
                writer.write(b"HTTP/1.1 302 Found\r\nLocation: http://inside.test/\r\nContent-Length: 0\r\n\r\n")
            else:
                writer.write(b"HTTP/1.1 200 OK\r\nConnection: keep-alive\r\nKeep-Alive: timeout=9\r\n"
                             b"Content-Length: 5\r\n\r\nhello")
            await writer.drain()
            writer.close()

        self.server, port = await _serve(site)
        self.net = Net({"site.test": [[PUBLIC]], "inside.test": [["10.0.0.5"]], "mixed.test": [[PUBLIC, "127.0.0.1"]],
                        "rebind.test": [[PUBLIC], ["169.254.169.254"]], "none.test": [[]]},
                       {(PUBLIC, 80): port, (PUBLIC, 443): port, (OTHER, 80): port})

    async def asyncTearDown(self):
        self.server.close()

    def guard(self, **kwargs):
        return NetGuard(resolve=self.net.resolve, connect=self.net.connect, **kwargs)

    async def test_a_public_page_is_fetched_and_the_connection_is_not_reused(self):
        async with self.guard() as guard:
            reply = await _raw(guard, b"GET http://site.test/a?b=1 HTTP/1.1\r\nHost: evil.test\r\n"
                                      b"Proxy-Connection: keep-alive\r\nProxy-Authorization: x\r\n\r\n")
        self.assertEqual(_status(reply), 200)
        self.assertTrue(reply.endswith(b"hello"))
        head = reply.split(b"\r\n\r\n")[0].lower()
        self.assertIn(b"connection: close", head)
        self.assertNotIn(b"keep-alive", head)
        sent = self.seen[0]
        self.assertTrue(sent.startswith(b"GET /a?b=1 HTTP/1.1\r\n"), sent)
        self.assertIn(b"host: site.test\r\n", sent.lower())
        self.assertNotIn(b"evil.test", sent)
        self.assertNotIn(b"proxy-", sent.lower())
        self.assertEqual(self.net.connects, [(PUBLIC, 80)])
        self.assertGreater(guard.bytes_moved, 0)

    async def test_refused_destinations_are_never_connected_to(self):
        targets = ("inside.test", "mixed.test", "localhost", "a.localhost", "LOCALHOST.", "printer.local",
                   "metadata.google.internal", "metadata.google.internal.", "metadata", "169.254.169.254",
                   "127.0.0.1", "[::1]", "[::ffff:169.254.169.254]", "[fd00:ec2::254]")
        async with self.guard() as guard:
            for host in targets:
                with self.subTest(host):
                    plain = await _raw(guard, f"GET http://{host}/ HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
                    tunnel = await _raw(guard, f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode())
                    self.assertEqual((_status(plain), _status(tunnel)), (403, 403))
        self.assertEqual(self.net.connects, [])
        self.assertEqual(sum(guard.refused.values()), 2 * len(targets))

    async def test_userinfo_does_not_disguise_the_host(self):
        async with self.guard() as guard:
            reply = await _raw(guard, b"GET http://site.test@127.0.0.1/ HTTP/1.1\r\nHost: site.test\r\n\r\n")
        self.assertEqual(_status(reply), 403)
        self.assertEqual(self.net.connects, [])

    async def test_other_ports_are_refused(self):
        async with self.guard() as guard:
            for request in (b"CONNECT site.test:22 HTTP/1.1\r\n\r\n", b"GET http://site.test:8080/ HTTP/1.1\r\n\r\n"):
                self.assertEqual(_status(await _raw(guard, request)), 403)
        self.assertEqual(self.net.connects, [])

    async def test_malformed_requests_get_400(self):
        async with self.guard() as guard:
            for request in (b"GET / HTTP/1.1\r\nHost: site.test\r\n\r\n", b"GET ftp://site.test/ HTTP/1.1\r\n\r\n",
                            b"GET file:///etc/passwd HTTP/1.1\r\n\r\n", b"CONNECT site.test HTTP/1.1\r\n\r\n",
                            b"GET http://[::1/ HTTP/1.1\r\n\r\n", b"rubbish\r\n\r\n"):
                with self.subTest(request):
                    self.assertEqual(_status(await _raw(guard, request)), 400)
        self.assertEqual(self.net.connects, [])

    async def test_a_name_that_changes_its_answer_is_checked_every_time_and_pinned(self):
        async with self.guard() as guard:
            request = b"GET http://rebind.test/ HTTP/1.1\r\n\r\n"
            self.assertEqual(_status(await _raw(guard, request)), 200)
            self.assertEqual(self.net.lookups, ["rebind.test"])      # one lookup per connection
            self.assertEqual(self.net.connects, [(PUBLIC, 80)])      # the checked address, not the name
            self.assertEqual(_status(await _raw(guard, request)), 403)
        self.assertEqual(len(self.net.connects), 1)

    async def test_a_redirect_to_a_private_address_is_refused_for_requests(self):
        async with self.guard() as guard:
            def go():
                with requests.Session() as session:
                    session.trust_env = False
                    session.proxies = {"http": guard.url, "https": guard.url}
                    return session.get("http://site.test/hop", timeout=5)
            response = await asyncio.to_thread(go)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.net.connects, [(PUBLIC, 80)])

    async def test_a_tunnel_moves_bytes_both_ways(self):
        async def echo(reader, writer):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
            writer.close()
        server, port = await _serve(echo)
        self.net.ports[(PUBLIC, 443)] = port
        blob = b"x" * 300_000
        async with self.guard() as guard:
            host, p = guard.url.removeprefix("http://").split(":")
            reader, writer = await asyncio.open_connection(host, int(p))
            writer.write(b"CONNECT site.test:443 HTTP/1.1\r\nHost: site.test:443\r\n\r\n")
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            self.assertEqual(_status(head), 200)

            async def send():
                writer.write(blob)
                await writer.drain()
                writer.write_eof()
            back, _ = await asyncio.wait_for(asyncio.gather(reader.read(), send()), 10)
            writer.close()
        server.close()
        self.assertEqual(back, blob)

    async def test_the_byte_budget_closes_the_door(self):
        async with self.guard(max_bytes=10) as guard:
            request = b"GET http://site.test/ HTTP/1.1\r\n\r\n"
            await _raw(guard, request)
            self.assertEqual(_status(await _raw(guard, request)), 403)
        self.assertEqual(guard.refused["budget"], 1)

    async def test_too_many_connections(self):
        async with self.guard(max_connections=1) as guard:
            host, port = guard.url.removeprefix("http://").split(":")
            _, idle = await asyncio.open_connection(host, int(port))
            await asyncio.sleep(0.05)
            reply = await _raw(guard, b"GET http://site.test/ HTTP/1.1\r\n\r\n")
            idle.close()
        self.assertEqual(_status(reply), 503)

    async def test_unreachable_names_and_big_heads(self):
        async with self.guard() as guard:
            self.assertEqual(_status(await _raw(guard, b"GET http://none.test/ HTTP/1.1\r\n\r\n")), 502)
            big = b"GET http://site.test/ HTTP/1.1\r\nX: " + b"a" * 70_000 + b"\r\n\r\n"
            self.assertEqual(_status(await _raw(guard, big)), 431)

    async def test_an_early_hints_reply_does_not_hide_the_final_head(self):
        async def hints(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\n"
                         b"HTTP/1.1 200 OK\r\nConnection: keep-alive\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
            writer.close()
        server, port = await _serve(hints)
        self.net.ports[(PUBLIC, 80)] = port
        async with self.guard() as guard:
            reply = await _raw(guard, b"GET http://site.test/ HTTP/1.1\r\n\r\n")
        server.close()
        self.assertIn(b"HTTP/1.1 200 OK", reply)
        self.assertIn(b"connection: close", reply.split(b"200 OK")[1].lower())
        self.assertTrue(reply.endswith(b"ok"))

    async def test_logs_name_the_host_but_never_the_address_bar(self):
        async with self.guard() as guard:
            with self.assertLogs("author_crawler.web.netguard", "INFO") as logs:
                await _raw(guard, b"GET http://inside.test/private/path?token=abc HTTP/1.1\r\n\r\n")
        text = "\n".join(logs.output)
        self.assertIn("inside.test", text)
        self.assertNotIn("token", text)
        self.assertNotIn("private/path", text)
