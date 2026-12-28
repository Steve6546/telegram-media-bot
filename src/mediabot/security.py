"""Security helpers: URL/SSRF validation, filename sanitization, safe paths."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import socket
import unicodedata
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .errors import BlockedUrlError, InvalidUrlError, UrlUnreachableError

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_DOMAIN_LIKE_RE = re.compile(r"^[\w-]+(?:\.[\w-]+)+(?::\d+)?(?:[/?#].*)?$", re.UNICODE)
_TRAILING_PUNCTUATION = ".,;:!?،؛…»”’\"'"
_BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".home.arpa",
    ".lan",
    ".intranet",
    ".corp",
    ".test",
    ".invalid",
    ".example",
)
_BLOCKED_HOSTS = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback", "metadata"}
_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
_BIDI_CONTROLS = {
    0x061C, 0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
    0x2066, 0x2067, 0x2068, 0x2069,
}
_FORBIDDEN_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_NUMERIC_HOST_RE = re.compile(r"^(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+))*$", re.IGNORECASE)


def strip_control_chars(text: str, *, keep_newlines: bool = False) -> str:
    """Remove C0/C1 controls and bidi override characters (keeps ZWJ/ZWNJ)."""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if code in _BIDI_CONTROLS:
            continue
        if code < 32 or code == 127 or 0x80 <= code <= 0x9F:
            if keep_newlines and ch in "\n\r\t":
                out.append(ch)
            continue
        out.append(ch)
    return "".join(out)


def extract_url_from_text(text: str) -> str | None:
    """Return the first URL-like token from a message, or None."""
    if not text:
        return None
    match = _URL_IN_TEXT_RE.search(text)
    if match:
        return match.group(0).rstrip(_TRAILING_PUNCTUATION)
    stripped = text.strip()
    if stripped and len(stripped.split()) == 1 and _DOMAIN_LIKE_RE.fullmatch(stripped):
        return "https://" + stripped.rstrip(_TRAILING_PUNCTUATION)
    return None


def is_public_ip(value: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for globally routable unicast addresses."""
    try:
        ip = ipaddress.ip_address(value) if isinstance(value, str) else value
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None and not is_public_ip(ip.sixtofour):
            return False
        elif ip.teredo is not None:
            server, client = ip.teredo
            if not is_public_ip(server) or not is_public_ip(client):
                return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        return False
    # Carrier-grade NAT (RFC 6598) and benchmarking ranges are not public services.
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    if isinstance(ip, ipaddress.IPv4Address) and ip in cgnat:
        return False
    return True


def validate_host(host: str) -> str:
    """Validate a public hostname or IP literal and return its canonical form."""
    host = host.strip().rstrip(".").lower()
    if not host:
        raise InvalidUrlError("empty hostname")
    if "%" in host:
        raise InvalidUrlError("IPv6 zone identifiers are not allowed")
    # IP literal (IPv4 or IPv6)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if not is_public_ip(ip):
            raise BlockedUrlError("private or non-global IP address")
        return ip.compressed if isinstance(ip, ipaddress.IPv6Address) else str(ip)

    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise InvalidUrlError("invalid internationalized hostname") from exc
    if len(ascii_host) > 253:
        raise InvalidUrlError("hostname too long")
    if ascii_host in _BLOCKED_HOSTS or any(ascii_host.endswith(sfx) for sfx in _BLOCKED_SUFFIXES):
        raise BlockedUrlError("local or internal hostname")
    if "." not in ascii_host:
        # Single-label names only resolve through local search domains.
        raise BlockedUrlError("single-label hostname is not a public internet host")
    # Reject shorthand/octal/hex IPv4 forms (e.g. 127.1, 0177.0.0.1, 0x7f.0.0.1);
    # valid dotted-quad literals were already handled above.
    if _NUMERIC_HOST_RE.fullmatch(ascii_host):
        raise BlockedUrlError("non-canonical numeric IP address")
    labels = ascii_host.split(".")
    if any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-") for label in labels):
        raise InvalidUrlError("invalid hostname label")
    return ascii_host


def normalize_url(raw: str, *, max_length: int = 2048) -> str:
    """Validate and canonicalize an http(s) URL without performing DNS queries."""
    if not isinstance(raw, str):
        raise InvalidUrlError("URL must be a string")
    candidate = raw.strip()
    if not candidate:
        raise InvalidUrlError("empty URL")
    if len(candidate) > max_length:
        raise InvalidUrlError("URL too long")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in candidate):
        raise InvalidUrlError("URL contains whitespace or control characters")
    if "://" not in candidate:
        candidate = "https://" + candidate

    parts = urlsplit(candidate)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise InvalidUrlError("only http and https URLs are allowed")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise InvalidUrlError("URLs with credentials are not allowed")
    try:
        port = parts.port
    except ValueError as exc:
        raise InvalidUrlError("invalid port") from exc
    if port is not None and port not in (80, 443):
        raise BlockedUrlError("non-standard ports are not allowed")
    host = validate_host(parts.hostname or "")
    is_v6 = ":" in host
    netloc = f"[{host}]" if is_v6 else host
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{netloc}:{port}"

    path = parts.path or "/"
    # Normalize percent-encoding only for obvious control characters; keep the
    # rest untouched so signed URLs are not broken.
    if any(token in path for token in ("\x00", "%00", "\\")):
        raise InvalidUrlError("invalid path")
    normalized = urlunsplit((scheme, netloc, path, parts.query, ""))
    if len(normalized) > max_length:
        raise InvalidUrlError("URL too long")
    return normalized


Resolver = Callable[[str, int], Awaitable[list[str]]]


async def _default_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


class UrlGuard:
    """Validates URLs and resolves hostnames, rejecting private network targets."""

    def __init__(
        self,
        *,
        max_length: int = 2048,
        resolver: Resolver | None = None,
        resolve_timeout: float = 5.0,
    ) -> None:
        self.max_length = max_length
        self._resolver = resolver or _default_resolver
        self.resolve_timeout = resolve_timeout

    def normalize(self, raw: str) -> str:
        return normalize_url(raw, max_length=self.max_length)

    async def validate(self, raw: str) -> str:
        """Normalize + DNS-resolve the host and require every address to be public."""
        normalized = self.normalize(raw)
        parts = urlsplit(normalized)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)

        # IP literals were already checked in normalize().
        try:
            ipaddress.ip_address(host)
            return normalized
        except ValueError:
            pass

        try:
            addresses = await asyncio.wait_for(self._resolver(host, port), timeout=self.resolve_timeout)
        except (socket.gaierror, TimeoutError, OSError) as exc:
            raise UrlUnreachableError(f"DNS resolution failed for {host!r}: {type(exc).__name__}") from exc
        if not addresses:
            raise UrlUnreachableError(f"DNS returned no addresses for {host!r}")
        for addr in addresses:
            if not is_public_ip(addr):
                raise BlockedUrlError(f"host {host!r} resolves to a non-public address")
        return normalized


def sanitize_filename(name: str | None, *, fallback: str = "media", max_length: int = 120) -> str:
    """Return a single safe filename component (no path separators, no controls)."""
    if not name:
        return fallback
    # Take only the last path component on both POSIX and Windows.
    candidate = name.replace("\\", "/").rsplit("/", 1)[-1]
    candidate = unicodedata.normalize("NFC", candidate)
    candidate = strip_control_chars(candidate)
    candidate = _FORBIDDEN_FILENAME_CHARS.sub("_", candidate)
    candidate = re.sub(r"\s+", " ", candidate).strip(" .")
    if not candidate or candidate in {".", ".."}:
        return fallback
    if candidate.split(".", 1)[0].lower() in _WINDOWS_RESERVED:
        candidate = "_" + candidate
    if len(candidate) > max_length:
        stem, dot, ext = candidate.rpartition(".")
        if dot and 1 <= len(ext) <= 8:
            candidate = stem[: max_length - len(ext) - 1].rstrip(" .") + "." + ext
        else:
            candidate = candidate[:max_length].rstrip(" .")
    return candidate or fallback


def safe_extension(ext: str | None, *, default: str = ".bin") -> str:
    """Return a short ASCII-alphanumeric extension with a leading dot."""
    if not ext:
        return default
    cleaned = ext.strip().lower().lstrip(".")
    if not cleaned or len(cleaned) > 5 or not cleaned.isascii() or not cleaned.isalnum():
        return default
    return "." + cleaned


def safe_join(root: Path, *parts: str | Path) -> Path:
    """Join paths and guarantee the result stays inside ``root`` (after resolving)."""
    # A backslash is a separator on Windows only; reject it in relative parts on
    # every OS so "..\\x" is never accepted anywhere.
    if any("\\" in part for part in parts if isinstance(part, str)):
        raise ValueError("path separators are not allowed in path components")
    base = root.resolve()
    candidate = base.joinpath(*parts).resolve()
    if candidate != base and base not in candidate.parents:
        raise ValueError("path escapes the storage root")
    return candidate


def hash_user_id(user_id: int, salt: str) -> str:
    """Opaque per-user directory name that cannot be trivially reversed."""
    digest = hashlib.sha256(f"{salt}:{user_id}".encode("utf-8")).hexdigest()
    return digest[:16]
