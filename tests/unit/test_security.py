"""Unit tests for URL/SSRF validation, filename sanitization and safe paths."""
from __future__ import annotations

import ipaddress
import socket

import pytest

from mediabot.errors import BlockedUrlError, InvalidUrlError, UrlUnreachableError
from mediabot.security import (
    UrlGuard,
    extract_url_from_text,
    hash_user_id,
    is_public_ip,
    normalize_url,
    safe_extension,
    safe_join,
    sanitize_filename,
    strip_control_chars,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://Example.COM/watch?v=1#frag", "https://example.com/watch?v=1"),
        ("youtube.com/watch?v=abc", "https://youtube.com/watch?v=abc"),
        ("HTTP://example.com:80/a", "http://example.com/a"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("https://example.com", "https://example.com/"),
        ("https://[2606:4700:4700::1111]/x", "https://[2606:4700:4700::1111]/x"),
        ("https://example.com:8443/not-allowed", None),
    ],
)
def test_normalize_url_valid_and_ports(raw: str, expected: str | None) -> None:
    if expected is None:
        with pytest.raises(BlockedUrlError):
            normalize_url(raw)
    else:
        assert normalize_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "ftp://example.com/file",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/plain,hi",
        "https://user:pass@example.com/",
        "https://user@example.com/",
        "https://example.com/a b",
        "https://example.com/\nnext",
        "https://example.com:99999/",
        "https://" + "a" * 300 + ".com/",
        "https://example.com/" + "x" * 3000,
    ],
)
def test_normalize_url_invalid(raw: str) -> None:
    with pytest.raises(InvalidUrlError):
        normalize_url(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "http://localhost/",
        "http://localhost:8080/",
        "http://127.0.0.1/",
        "http://127.1/",
        "http://10.0.0.5/",
        "http://172.16.0.1/",
        "http://192.168.1.10/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/",
        "http://0.0.0.0/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[fe80::1]/",
        "http://[fc00::1]/",
        "http://2130706433/",
        "http://0x7f000001/",
        "http://service.local/",
        "http://metadata.google.internal/",
        "http://printer/",
        "http://example.com:8080/",
        "http://example.com:22/",
    ],
)
def test_normalize_url_blocks_ssrf_targets(raw: str) -> None:
    with pytest.raises((BlockedUrlError, InvalidUrlError)):
        normalize_url(raw)


def test_public_ip_classification() -> None:
    assert is_public_ip("8.8.8.8")
    assert is_public_ip("1.1.1.1")
    assert is_public_ip("2606:4700:4700::1111")
    for bad in [
        "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
        "100.64.0.1", "0.0.0.0", "224.0.0.1", "255.255.255.255", "::1", "fe80::1",
        "fc00::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "not-an-ip",
    ]:
        assert not is_public_ip(bad), bad
    assert not is_public_ip(ipaddress.ip_address("192.168.0.1"))


def test_extract_url_from_text() -> None:
    assert extract_url_from_text("حمّل هذا https://example.com/v/1، من فضلك") == "https://example.com/v/1"
    assert extract_url_from_text("https://example.com/x.") == "https://example.com/x"
    assert extract_url_from_text("youtube.com/watch?v=abc") == "https://youtube.com/watch?v=abc"
    assert extract_url_from_text("مرحبا كيف حالك") is None
    assert extract_url_from_text("") is None
    assert extract_url_from_text("ftp://example.com/x") is None


async def test_url_guard_resolver_accepts_public() -> None:
    calls: list[tuple[str, int]] = []

    async def resolver(host: str, port: int) -> list[str]:
        calls.append((host, port))
        return ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]

    guard = UrlGuard(resolver=resolver)
    assert await guard.validate("example.com/video") == "https://example.com/video"
    assert calls == [("example.com", 443)]


async def test_url_guard_rejects_private_dns_and_mixed_answers() -> None:
    async def private_resolver(host: str, port: int) -> list[str]:
        return ["127.0.0.1"]

    async def mixed_resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34", "10.0.0.2"]

    for resolver in (private_resolver, mixed_resolver):
        guard = UrlGuard(resolver=resolver)
        with pytest.raises(BlockedUrlError):
            await guard.validate("https://rebind.example.com/x")


async def test_url_guard_dns_failure_and_timeout() -> None:
    async def failing(host: str, port: int) -> list[str]:
        raise socket.gaierror("no such host")

    with pytest.raises(UrlUnreachableError):
        await UrlGuard(resolver=failing).validate("https://does-not-resolve.example.com/")

    async def slow(host: str, port: int) -> list[str]:
        import asyncio

        await asyncio.sleep(1)
        return ["93.184.216.34"]

    with pytest.raises(UrlUnreachableError):
        await UrlGuard(resolver=slow, resolve_timeout=0.05).validate("https://slow.example.com/")

    async def empty(host: str, port: int) -> list[str]:
        return []

    with pytest.raises(UrlUnreachableError):
        await UrlGuard(resolver=empty).validate("https://empty.example.com/")


def test_url_guard_ip_literal_skips_dns() -> None:
    async def resolver(host: str, port: int) -> list[str]:  # pragma: no cover
        raise AssertionError("resolver should not be called for IP literals")

    guard = UrlGuard(resolver=resolver)
    assert guard.normalize("https://8.8.8.8/x") == "https://8.8.8.8/x"
    with pytest.raises(BlockedUrlError):
        guard.normalize("http://[::1]/")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../../etc/passwd", "passwd"),
        ("..\\..\\windows\\evil.mp4", "evil.mp4"),
        ("  my:video?.mp4  ", "my_video_.mp4"),
        ("clip\x00\x1fname.mp4", "clipname.mp4"),
        ("clip\u202egnp.exe", "clipgnp.exe"),
        ("CON.mp4", "_CON.mp4"),
        ("..", "media"),
        ("", "media"),
        (None, "media"),
        ("a/b/c.mp3", "c.mp3"),
    ],
)
def test_sanitize_filename(raw: str | None, expected: str) -> None:
    assert sanitize_filename(raw, fallback="media") == expected


def test_sanitize_filename_length_and_unicode() -> None:
    name = sanitize_filename("مقطع " + "طويل" * 100 + ".mp4", max_length=40)
    assert len(name) <= 40
    assert name.endswith(".mp4")
    assert sanitize_filename("فيديو رائع.mp4") == "فيديو رائع.mp4"


def test_strip_control_chars_keeps_newlines_when_asked() -> None:
    assert strip_control_chars("a\x00b\u202ec") == "abc"
    assert strip_control_chars("a\nb", keep_newlines=True) == "a\nb"
    assert strip_control_chars("a\nb") == "ab"


def test_safe_extension_and_join(tmp_path) -> None:
    assert safe_extension("MP4") == ".mp4"
    assert safe_extension(".tar.gz") == ".bin"
    assert safe_extension("") == ".bin"
    assert safe_extension("a/b") == ".bin"
    assert safe_extension("mp4?x") == ".bin"
    assert safe_extension("7z") == ".7z"
    root = tmp_path / "root"
    root.mkdir()
    assert safe_join(root, "a", "b") == (root / "a" / "b").resolve()
    with pytest.raises(ValueError):
        safe_join(root, "..", "escape")
    with pytest.raises(ValueError):
        safe_join(root, "..\\escape")


def test_hash_user_id_is_stable_and_salted() -> None:
    a = hash_user_id(12345, "salt-one")
    assert a == hash_user_id(12345, "salt-one")
    assert a != hash_user_id(12345, "salt-two")
    assert a != hash_user_id(54321, "salt-one")
    assert "12345" not in a
