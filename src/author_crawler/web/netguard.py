"""A forward proxy that lets a browser reach public web addresses and nothing else.

The hosted crawler opens pages written by strangers, and a page (or a redirect)
can point the browser at the machine's own services, a cloud metadata address
or the private network. Chromium is told to send every request here instead.
This proxy decides from the *addresses*, not the names: the host is resolved
once per connection, every address must be public (one private answer refuses
the whole request, so a name can't be half-public), and the connection goes to
one of exactly those addresses, never to the name again. That closes DNS
rebinding between the check and the connect.

It speaks just what a browser needs: CONNECT tunnels (https) and absolute-form
`http://` requests. Plain requests are rewritten to origin-form, get a Host
header from the URL, and use `Connection: close` both ways so the browser can't
reuse a connection to host A for host B.

`resolve` and `connect` can be replaced. That exists for tests, to map a
"public" address onto a local fake site; the hosted worker never replaces them.
Only host names and reasons are logged, never whole URLs or query strings.
"""

from __future__ import annotations

import asyncio
import collections
import ipaddress
import logging
import socket
from typing import Awaitable, Callable
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

HEAD_LIMIT = 64 * 1024
HEAD_TIMEOUT = 30.0
CHUNK = 64 * 1024

_REFUSED_NAMES = {"localhost", "metadata", "metadata.google.internal"}
_REFUSED_SUFFIXES = (".localhost", ".local", ".internal")
_HOP_BY_HOP = {"connection", "keep-alive", "proxy-connection", "proxy-authenticate",
               "proxy-authorization", "te", "trailer"}

Resolve = Callable[[str, int], Awaitable[list[str]]]
Connect = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


# ── Addresses ─────────────────────────────────────────────────────────────────

def is_public(address: str) -> bool:
    """True only for an address on the public internet. Anything unparseable is False."""
    try:
        ip = ipaddress.ip_address(address.strip().split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return is_public(str(ip.ipv4_mapped))
        packed = ip.packed
        if ip.sixtofour is not None:
            return is_public(str(ip.sixtofour)) and _base_ok(ip)
        if ip in _TEREDO or ip in _NAT64_LOCAL:
            return False
        if ip in _NAT64:
            # Python calls this prefix reserved, so only the embedded address counts.
            return is_public(str(ipaddress.IPv4Address(packed[-4:])))
        if ip in _COMPATIBLE:
            return is_public(str(ipaddress.IPv4Address(packed[-4:])))
    return _base_ok(ip)


def _base_ok(ip) -> bool:
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified
                                 or ip.is_loopback or ip.is_link_local or ip.is_private)


_TEREDO = ipaddress.ip_network("2001::/32")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_COMPATIBLE = ipaddress.ip_network("::/96")


def _normal_host(host: str) -> str:
    return host.strip().lower().rstrip(".")


def _refused_name(host: str) -> bool:
    return (not host or host in _REFUSED_NAMES or host.endswith(_REFUSED_SUFFIXES))


def _literal(host: str) -> str | None:
    """The address when `host` is an IP literal (IPv6 may be in brackets)."""
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        ipaddress.ip_address(bare.split("%", 1)[0])
    except ValueError:
        return None
    return bare


async def _default_resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def _default_connect(ip: str, port: int):
    return await asyncio.open_connection(ip, port, limit=HEAD_LIMIT)


# ── Heads ─────────────────────────────────────────────────────────────────────

class _Bad(Exception):
    """A reply to send instead of going on: (status, reason, text)."""

    def __init__(self, status: int, reason: str, text: str = "") -> None:
        super().__init__(reason)
        self.status, self.reason, self.text = status, reason, text or reason


def _parse_headers(lines: list[str]) -> list[tuple[str, str]]:
    headers = []
    for line in lines:
        if not line:
            continue
        if line[0] in " \t" or ":" not in line:
            raise ValueError("bad header")
        name, value = line.split(":", 1)
        if not name or name != name.strip():
            raise ValueError("bad header")
        headers.append((name, value.strip()))
    return headers


def _split_head(raw: bytes) -> tuple[str, list[tuple[str, str]]]:
    try:
        text = raw.decode("latin-1")
        lines = text.split("\r\n")
        return lines[0], _parse_headers(lines[1:])
    except ValueError:
        raise _Bad(400, "malformed") from None


def _tokens(headers: list[tuple[str, str]], name: str) -> set[str]:
    out: set[str] = set()
    for key, value in headers:
        if key.lower() == name:
            out.update(t.strip().lower() for t in value.split(","))
    return out


def _target(target: str, connect: bool) -> tuple[str, int, str]:
    """(host, port, origin-form path) of a request target; _Bad(400) when malformed."""
    if any(c in target for c in " \t\r\n\\") or not target.isascii():
        raise _Bad(400, "malformed")
    try:
        if connect:
            parts = urlsplit("//" + target)
            if parts.hostname is None or parts.port is None or parts.path or parts.query or "@" in target:
                raise ValueError
            return parts.hostname, parts.port, ""
        if not target[:7].lower() == "http://":
            raise ValueError
        parts = urlsplit(target)
        if not parts.hostname:
            raise ValueError
        port = parts.port or 80
    except ValueError:
        raise _Bad(400, "malformed") from None
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return parts.hostname, port, path


def _host_header(host: str, port: int | None) -> str:
    shown = f"[{host}]" if ":" in host else host
    return shown if port in (None, 80) else f"{shown}:{port}"


# ── The proxy ─────────────────────────────────────────────────────────────────

class _Activity:
    """When either direction last moved data: one idle clock for both."""

    def __init__(self) -> None:
        self.last = asyncio.get_running_loop().time()

    def touch(self) -> None:
        self.last = asyncio.get_running_loop().time()


class NetGuard:
    def __init__(
        self,
        *,
        resolve: Resolve | None = None,
        connect: Connect | None = None,
        ports=frozenset({80, 443}),
        max_connections: int = 200,
        max_bytes: int | None = None,
        connect_timeout: float = 15.0,
        idle_timeout: float = 60.0,
    ) -> None:
        self._resolve = resolve or _default_resolve
        self._connect = connect or _default_connect
        self._ports = frozenset(ports)
        self._max_connections = max_connections
        self._max_bytes = max_bytes
        self._connect_timeout = connect_timeout
        self._idle_timeout = idle_timeout
        self._server: asyncio.base_events.Server | None = None
        self._port = 0
        self._tasks: set[asyncio.Task] = set()
        self._drains: set[asyncio.Task] = set()  # refused connections being answered
        self._over_budget = False
        self.refused: collections.Counter = collections.Counter()
        self.bytes_moved = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle, "127.0.0.1", 0, limit=HEAD_LIMIT
        )
        self._port = self._server.sockets[0].getsockname()[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        self._cancel_all()
        for task in list(self._drains):
            task.cancel()
        everything = list(self._tasks | self._drains)
        if everything:
            await asyncio.gather(*everything, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None

    async def __aenter__(self) -> "NetGuard":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    def _cancel_all(self) -> None:
        for task in list(self._tasks):
            task.cancel()

    # One client connection.
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        upstream_writer = None
        try:
            if self._over_budget:
                self.refused["budget"] += 1
                await self._refuse_early(reader, writer, task, 403, "budget")
                return
            if len(self._tasks) >= self._max_connections:
                self.refused["busy"] += 1
                await self._refuse_early(reader, writer, task, 503, "too many connections")
                return
            self._tasks.add(task)
            upstream_writer = await self._serve(reader, writer)
        except asyncio.CancelledError:
            pass
        except _Bad as bad:
            if bad.status == 431:
                await _drain(reader, 256 * 1024, 1.0)  # else the close resets the reply
            await self._reply(writer, bad.status, bad.text)
        except Exception as exc:
            logger.info("proxy connection failed: %s", type(exc).__name__)
        finally:
            self._tasks.discard(task)
            if upstream_writer is not None:
                await _close(upstream_writer)
            await _close(writer)

    async def _refuse_early(self, reader, writer, task, status: int, text: str) -> None:
        """Answer a connection we won't serve. The request is read first: closing
        with it unread would reset the connection and hide the reply. These
        don't count as served ones, but past twice the limit we just close."""
        if len(self._drains) >= 2 * self._max_connections:
            return
        self._drains.add(task)
        try:
            await _drain(reader, HEAD_LIMIT, 5.0, until=b"\r\n\r\n")
            await self._reply(writer, status, text)
        finally:
            self._drains.discard(task)

    async def _serve(self, reader, writer):
        """Serve one request; returns the upstream writer so _handle closes it."""
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
        except asyncio.IncompleteReadError:
            return None
        except asyncio.LimitOverrunError:
            raise _Bad(431, "request head too large") from None
        except asyncio.TimeoutError:
            raise _Bad(408, "request head too slow") from None
        if len(raw) > HEAD_LIMIT:
            raise _Bad(431, "request head too large")
        start, headers = _split_head(raw[:-4])
        pieces = start.split(" ")
        if len(pieces) != 3 or pieces[2] not in ("HTTP/1.0", "HTTP/1.1"):
            raise _Bad(400, "malformed")
        method, target, _ = pieces
        is_connect = method == "CONNECT"
        host, port, path = _target(target, is_connect)

        upstream = None
        try:
            upstream = await self._open(host, port)
            ureader, uwriter = upstream
            if is_connect:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await self._tunnel(reader, writer, ureader, uwriter)
            else:
                await self._plain(method, path, host, port, headers, reader, writer, ureader, uwriter)
        except BaseException:
            if upstream is not None:
                await _close(upstream[1])
            raise
        return upstream[1]

    # Decide, resolve once, connect to a checked address.
    async def _open(self, host: str, port: int):
        name = _normal_host(host)
        if port not in self._ports:
            self._refuse("port", name)
        if _refused_name(name):
            self._refuse("name", name)
        literal = _literal(name)
        if literal is not None:
            addresses = [literal]
        else:
            try:
                addresses = list(dict.fromkeys(
                    await asyncio.wait_for(self._resolve(name, port), self._connect_timeout)))
            except asyncio.TimeoutError:
                raise _Bad(504, "name lookup timed out") from None
            except Exception:
                raise _Bad(502, "name lookup failed") from None
            if not addresses:
                raise _Bad(502, "name lookup failed")
        if not all(is_public(a) for a in addresses):
            self._refuse("address", name)
        timed_out = 0
        for ip in addresses:
            try:
                return await asyncio.wait_for(self._connect(ip, port), self._connect_timeout)
            except asyncio.TimeoutError:
                timed_out += 1
            except OSError:
                pass
        if timed_out == len(addresses):
            raise _Bad(504, "connection timed out")
        raise _Bad(502, "connection failed")

    def _refuse(self, reason: str, host: str) -> None:
        self.refused[reason] += 1
        logger.info("refused %s: %s", host, reason)
        raise _Bad(403, f"refused: {reason}")

    async def _plain(self, method, path, host, port, headers, reader, writer, ureader, uwriter):
        upgrade = "upgrade" in _tokens(headers, "connection") and any(
            k.lower() == "upgrade" for k, _ in headers)
        drop = {t for t in _tokens(headers, "connection")} | _HOP_BY_HOP | {"host"}
        out = [f"{method} {path} HTTP/1.1", f"Host: {_host_header(host, port)}"]
        for key, value in headers:
            if key.lower() == "upgrade" and upgrade:
                out.append(f"{key}: {value}")
            elif key.lower() not in drop and not key.lower().startswith("proxy-"):
                out.append(f"{key}: {value}")
        out.append("Connection: Upgrade" if upgrade else "Connection: close")
        head = ("\r\n".join(out) + "\r\n\r\n").encode("latin-1")
        uwriter.write(head)
        await uwriter.drain()
        self._count(len(head))

        activity = _Activity()
        request_pump = asyncio.create_task(
            self._pump(reader, uwriter, activity, half_close=False))
        try:
            for _ in range(10):
                raw = await self._read_response_head(ureader)
                status_line, rheaders = _split_head(raw[:-4])
                try:
                    code = int(status_line.split(" ", 2)[1])
                except (IndexError, ValueError):
                    raise _Bad(502, "bad response") from None
                if code == 101:
                    if not upgrade:
                        raise _Bad(502, "bad response")
                    writer.write(raw)
                    await writer.drain()
                    self._count(len(raw))
                    await self._both(request_pump, self._pump(ureader, writer, activity))
                    return
                if 100 <= code < 200:
                    writer.write(raw)
                    await writer.drain()
                    self._count(len(raw))
                    continue
                writer.write(self._final_head(status_line, rheaders))
                await writer.drain()
                self._count(len(raw))
                await self._pump(ureader, writer, activity)
                return
            raise _Bad(502, "bad response")
        finally:
            request_pump.cancel()
            await asyncio.gather(request_pump, return_exceptions=True)

    async def _read_response_head(self, ureader) -> bytes:
        try:
            raw = await asyncio.wait_for(ureader.readuntil(b"\r\n\r\n"), self._idle_timeout)
        except asyncio.TimeoutError:
            raise _Bad(504, "upstream timed out") from None
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            raise _Bad(502, "bad response") from None
        if len(raw) > HEAD_LIMIT:
            raise _Bad(502, "response head too large")
        return raw

    @staticmethod
    def _final_head(status_line: str, headers: list[tuple[str, str]]) -> bytes:
        drop = _tokens(headers, "connection") | {"keep-alive", "connection", "proxy-connection"}
        lines = [status_line]
        lines += [f"{k}: {v}" for k, v in headers if k.lower() not in drop]
        lines.append("Connection: close")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

    async def _tunnel(self, creader, cwriter, ureader, uwriter) -> None:
        activity = _Activity()
        await self._both(
            self._pump(creader, uwriter, activity),
            self._pump(ureader, cwriter, activity),
        )

    async def _both(self, first, second) -> None:
        """Run two pumps to the end; if one fails, stop the other and re-raise."""
        tasks = [t if isinstance(t, asyncio.Task) else asyncio.create_task(t) for t in (first, second)]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                task.result()
            if pending:
                await asyncio.wait(pending)
                for task in pending:
                    task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _pump(self, reader, writer, activity: _Activity, half_close: bool = True) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                data = await asyncio.wait_for(reader.read(CHUNK), self._idle_timeout)
            except asyncio.TimeoutError:
                if loop.time() - activity.last < self._idle_timeout:
                    continue  # the other direction is still moving
                raise
            if not data:
                break
            activity.touch()
            self._count(len(data))
            writer.write(data)
            await writer.drain()
        if half_close and writer.can_write_eof():
            try:
                writer.write_eof()
            except (OSError, RuntimeError):
                pass

    def _count(self, n: int) -> None:
        self.bytes_moved += n
        if self._max_bytes is not None and self.bytes_moved >= self._max_bytes and not self._over_budget:
            self._over_budget = True
            logger.info("byte budget reached; closing connections")
            self._cancel_all()

    async def _reply(self, writer, status: int, text: str) -> None:
        reasons = {400: "Bad Request", 403: "Forbidden", 408: "Request Timeout",
                   431: "Request Header Fields Too Large", 502: "Bad Gateway",
                   503: "Service Unavailable", 504: "Gateway Timeout"}
        body = (text + "\n").encode("ascii", "replace")
        head = (f"HTTP/1.1 {status} {reasons.get(status, 'Error')}\r\n"
                f"Content-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n").encode("ascii")
        try:
            writer.write(head + body)
            await asyncio.wait_for(writer.drain(), 5)
        except Exception:
            pass


async def _drain(reader, limit: int, timeout: float, until: bytes | None = None) -> None:
    """Read and discard what the client is still sending, within limits."""
    async def go() -> None:
        seen = 0
        while seen < limit:
            if until is not None:
                try:
                    await reader.readuntil(until)
                except asyncio.LimitOverrunError:
                    await reader.read(CHUNK)
                    continue
                return
            data = await reader.read(CHUNK)
            if not data:
                return
            seen += len(data)
    try:
        await asyncio.wait_for(go(), timeout)
    except (Exception, asyncio.TimeoutError):
        pass


async def _close(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), 5)
    except (Exception, asyncio.CancelledError):
        pass
