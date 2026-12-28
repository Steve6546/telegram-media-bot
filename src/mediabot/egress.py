"""Localhost filtering proxy that prevents yt-dlp from reaching private networks.

Validating only the URL the user sent is not enough: yt-dlp resolves hostnames,
follows redirects and discovers media URLs on its own. When this proxy is passed
to yt-dlp via ``--proxy``, every plain-HTTP request and every HTTPS ``CONNECT``
tunnel is validated and connected to an already-checked public IP address.
Redirects to private addresses and DNS rebinding therefore fail at connection
time instead of reaching loopback, LAN or cloud-metadata services.

Only standard HTTP proxying is implemented (absolute-form HTTP + CONNECT), which
is all yt-dlp needs for HTTP/HTTPS media downloads. The proxy listens on
127.0.0.1 with an ephemeral port and is meant to be used only by this process.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from .errors import BlockedUrlError, InvalidUrlError
from .security import is_public_ip, validate_host

logger = logging.getLogger(__name__)

_MAX_HEADER_BYTES = 64 * 1024
_RESPONSE_403 = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_RESPONSE_400 = b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_RESPONSE_502 = b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_HOP_BY_HOP = frozenset({"connection", "proxy-connection", "proxy-authorization", "keep-alive"})

Resolver = Callable[[str, int], Awaitable[list[str]]]


class EgressBlockedError(Exception):
    """The requested destination is private, local or otherwise disallowed."""


class EgressUpstreamError(Exception):
    """DNS resolution or the TCP connection to a public target failed."""


class _BadRequestError(Exception):
    pass


@dataclass(slots=True)
class EgressStats:
    accepted: int = 0
    blocked: int = 0
    failed: int = 0
    active: int = 0


async def _default_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _parse_authority(authority: str) -> tuple[str, int]:
    """Parse ``host:port`` / ``[v6]:port`` from a CONNECT request."""
    authority = authority.strip()
    if not authority:
        raise _BadRequestError("empty authority")
    if authority.startswith("["):
        end = authority.find("]")
        if end == -1 or end + 1 >= len(authority) or authority[end + 1] != ":":
            raise _BadRequestError("invalid IPv6 authority")
        host = authority[1:end]
        port_text = authority[end + 2:]
    else:
        if authority.count(":") != 1:
            raise _BadRequestError("invalid authority")
        host, port_text = authority.rsplit(":", 1)
    if not host or not port_text.isdigit():
        raise _BadRequestError("invalid host or port")
    if any(ch in host for ch in "/\\@?# \t\r\n"):
        raise _BadRequestError("invalid characters in host")
    port = int(port_text)
    if not (1 <= port <= 65535):
        raise _BadRequestError("port out of range")
    return host, port


class EgressGuardProxy:
    """Filtering HTTP proxy for yt-dlp.

    ``allow_private`` exists only for deterministic tests against local servers;
    production code always uses the default (public addresses only).
    """

    def __init__(
        self,
        *,
        allow_private: bool = False,
        resolver: Resolver | None = None,
        resolve_timeout: float = 5.0,
        connect_timeout: float = 8.0,
        handshake_timeout: float = 15.0,
    ) -> None:
        self.allow_private = allow_private
        self._resolver = resolver or _default_resolver
        self.resolve_timeout = resolve_timeout
        self.connect_timeout = connect_timeout
        self.handshake_timeout = handshake_timeout
        self.stats = EgressStats()
        self._server: asyncio.AbstractServer | None = None
        self._port = 0
        self._client_tasks: set[asyncio.Task[None]] = set()
        self._closing = False

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        if not self._port:
            raise RuntimeError("proxy is not started")
        return f"http://127.0.0.1:{self._port}"

    @property
    def running(self) -> bool:
        return self._server is not None

    async def start(self) -> None:
        if self._server is not None:
            return
        self._closing = False
        self._server = await asyncio.start_server(
            self._on_client, "127.0.0.1", 0, limit=_MAX_HEADER_BYTES
        )
        sock = self._server.sockets[0]
        self._port = int(sock.getsockname()[1])

    async def close(self) -> None:
        self._closing = True
        server, self._server = self._server, None
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except Exception:  # pragma: no cover - defensive
                pass
        tasks = list(self._client_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._client_tasks.clear()
        self._port = 0

    async def __aenter__(self) -> "EgressGuardProxy":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closing:
            writer.close()
            return
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._client_tasks.add(task)
        task.add_done_callback(self._client_tasks.discard)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.stats.active += 1
        try:
            try:
                header_block = await asyncio.wait_for(
                    reader.readuntil(b"\r\n\r\n"), timeout=self.handshake_timeout
                )
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionError, OSError):
                return

            try:
                lines = header_block[:-4].split(b"\r\n")
                request_line = lines[0].decode("latin-1")
                parts = request_line.split(" ")
                if len(parts) != 3 or not parts[2].startswith("HTTP/"):
                    raise _BadRequestError("malformed request line")
                method, target, version = parts
                headers = self._parse_headers(lines[1:])

                if method.upper() == "CONNECT":
                    await self._handle_connect(target, reader, writer)
                else:
                    await self._handle_http(method, target, version, headers, reader, writer)
            except _BadRequestError:
                await self._respond(writer, _RESPONSE_400)
            except EgressBlockedError:
                self.stats.blocked += 1
                await self._respond(writer, _RESPONSE_403)
            except EgressUpstreamError:
                self.stats.failed += 1
                await self._respond(writer, _RESPONSE_502)
            except (ConnectionError, OSError, asyncio.CancelledError):
                pass
            except Exception as exc:  # pragma: no cover - defensive: never leak task exceptions
                self.stats.failed += 1
                logger.debug("egress proxy connection failed: %s", type(exc).__name__)
                await self._respond(writer, _RESPONSE_502)
        finally:
            self.stats.active -= 1
            await self._close_writer(writer)

    @staticmethod
    def _parse_headers(lines: list[bytes]) -> list[tuple[str, str]]:
        headers: list[tuple[str, str]] = []
        for raw in lines:
            if not raw:
                continue
            if b":" not in raw:
                raise _BadRequestError("malformed header")
            name, _, value = raw.partition(b":")
            try:
                headers.append((name.decode("latin-1").strip(), value.decode("latin-1").strip()))
            except UnicodeError as exc:  # pragma: no cover - latin-1 never fails
                raise _BadRequestError("invalid header") from exc
        return headers

    async def _resolve_public(self, host: str, port: int) -> list[str]:
        """Return validated IP addresses (IPv4 first) for a target host."""
        if not (1 <= port <= 65535):
            raise EgressBlockedError("port out of range")
        host = host.strip()
        if not host or any(ch in host for ch in "/\\@?# \t\r\n"):
            raise _BadRequestError("invalid host")
        if self.allow_private:
            canonical = host.strip("[]").rstrip(".").lower()
        else:
            try:
                canonical = validate_host(host)
            except (BlockedUrlError, InvalidUrlError) as exc:
                raise EgressBlockedError("invalid or non-public target host") from exc

        try:
            literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(canonical)
        except ValueError:
            literal = None
        if literal is not None:
            if not self.allow_private and not is_public_ip(literal):
                raise EgressBlockedError("private or non-global IP literal")
            return [str(literal)]

        try:
            raw_addresses = await asyncio.wait_for(
                self._resolver(canonical, port), timeout=self.resolve_timeout
            )
        except (socket.gaierror, TimeoutError, OSError, asyncio.TimeoutError) as exc:
            raise EgressUpstreamError(f"DNS resolution failed: {type(exc).__name__}") from exc
        if not raw_addresses:
            raise EgressUpstreamError("DNS returned no addresses")

        parsed: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for value in raw_addresses:
            try:
                ip = ipaddress.ip_address(value)
            except ValueError as exc:
                raise EgressUpstreamError("DNS returned an invalid address") from exc
            if not self.allow_private and not is_public_ip(ip):
                raise EgressBlockedError("host resolves to a non-public address")
            if ip not in parsed:
                parsed.append(ip)
        # Prefer IPv4 so hosts with unreachable IPv6 routes do not stall downloads.
        parsed.sort(key=lambda ip: 0 if isinstance(ip, ipaddress.IPv4Address) else 1)
        return [str(ip) for ip in parsed]

    async def _open_public(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        addresses = await self._resolve_public(host, port)
        last_error: BaseException | None = None
        for address in addresses:
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(address, port, limit=_MAX_HEADER_BYTES),
                    timeout=self.connect_timeout,
                )
            except (OSError, TimeoutError, asyncio.TimeoutError) as exc:
                last_error = exc
        raise EgressUpstreamError(f"could not connect: {type(last_error).__name__ if last_error else 'unknown'}")

    async def _handle_connect(
        self, target: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        host, port = _parse_authority(target)
        up_reader, up_writer = await self._open_public(host, port)
        self.stats.accepted += 1
        try:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await self._relay_tunnel(reader, writer, up_reader, up_writer)
        finally:
            await self._close_writer(up_writer)

    async def _handle_http(
        self,
        method: str,
        target: str,
        version: str,
        headers: list[tuple[str, str]],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if target.startswith("/"):
            host_header = next((v for k, v in headers if k.lower() == "host"), "")
            if not host_header:
                raise _BadRequestError("origin-form request without Host")
            url = f"http://{host_header}{target}"
        else:
            url = target
        try:
            parts = urlsplit(url)
            port = parts.port or 80
        except ValueError as exc:
            raise _BadRequestError("invalid proxy target URL") from exc
        if parts.scheme.lower() != "http":
            raise _BadRequestError("only plain http is accepted in forward-proxy form")
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            raise _BadRequestError("credentials are not allowed in proxy targets")
        host = parts.hostname or ""
        if not host or any(ord(ch) < 32 or ch == "\\" for ch in parts.path):
            raise _BadRequestError("invalid proxy target")
        # Unlike the user-facing UrlGuard, the proxy allows any public port so
        # legitimate redirects/CDNs on non-standard ports still work. Private
        # and loopback addresses are rejected by _resolve_public below.

        up_reader, up_writer = await self._open_public(host, port)
        self.stats.accepted += 1
        try:
            host_value = f"[{host}]" if ":" in host else host
            if port != 80:
                host_value = f"{host_value}:{port}"
            path = parts.path or "/"
            if parts.query:
                path = f"{path}?{parts.query}"
            out_lines = [f"{method} {path} {version}", f"Host: {host_value}"]
            for name, value in headers:
                low = name.lower()
                if low == "host" or low in _HOP_BY_HOP:
                    continue
                out_lines.append(f"{name}: {value}")
            out_lines.append("Connection: close")
            payload = ("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1")
            up_writer.write(payload)
            await up_writer.drain()
            await self._relay_http(reader, writer, up_reader, up_writer)
        finally:
            await self._close_writer(up_writer)

    @staticmethod
    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            try:
                if writer.can_write_eof():
                    writer.write_eof()
            except (OSError, RuntimeError, NotImplementedError):
                pass

    async def _relay_tunnel(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        up_writer: asyncio.StreamWriter,
    ) -> None:
        to_up = asyncio.create_task(self._pipe(client_reader, up_writer))
        to_client = asyncio.create_task(self._pipe(up_reader, client_writer))
        try:
            _done, pending = await asyncio.wait({to_up, to_client}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            for task in (to_up, to_client):
                if not task.done():
                    task.cancel()

    async def _relay_http(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        up_writer: asyncio.StreamWriter,
    ) -> None:
        # The upstream response ends the exchange because we forced Connection: close.
        to_up = asyncio.create_task(self._pipe(client_reader, up_writer))
        to_client = asyncio.create_task(self._pipe(up_reader, client_writer))
        try:
            await to_client
        finally:
            if not to_up.done():
                to_up.cancel()
            await asyncio.gather(to_up, return_exceptions=True)

    @staticmethod
    async def _respond(writer: asyncio.StreamWriter, payload: bytes) -> None:
        try:
            writer.write(payload)
            await writer.drain()
        except (ConnectionError, OSError):
            pass

    @staticmethod
    async def _close_writer(writer: asyncio.StreamWriter) -> None:
        try:
            writer.close()
            await writer.wait_closed()
        except (ConnectionError, OSError, RuntimeError, asyncio.CancelledError):
            pass
