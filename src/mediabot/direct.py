"""Direct HTTP media downloader with full SSRF / DNS-rebinding protection.

When a user sends a URL that looks like a direct media file, probing it with a
HEAD (falling back to a one-byte Range GET) is much faster than running the
yt-dlp generic extractor. Every request in this module follows the same
security policy as the yt-dlp path:

* static URL validation through ``normalize_url`` (scheme, credentials, port,
  hostname rules);
* DNS validation through ``UrlGuard`` plus a pinning resolver that only ever
  returns globally routable addresses (prevents DNS rebinding between check and
  connect);
* manual redirect handling: every hop is re-validated (max 5 hops);
* no environment proxy usage, only http/https on ports 80/443;
* streaming to disk with hard size limits, no full-file buffering in RAM;
* cooperative cancellation with immediate partial-file cleanup.
"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import logging
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

from .config import Settings
from .errors import (
    BlockedUrlError,
    DownloadError,
    DownloadTimeoutError,
    FileTooLargeError,
    InvalidUrlError,
    JobCancelledError,
    MediaUnavailableError,
)
from .models import AUDIO_EXTS, VIDEO_EXTS, MediaFormat, MediaInfo, ProgressUpdate
from .process import CancellationToken
from .telemetry import JobTrace
from .security import is_public_ip, normalize_url, safe_extension, sanitize_filename, validate_host

logger = logging.getLogger(__name__)

_MEDIA_EXTS = VIDEO_EXTS | AUDIO_EXTS
_CONTENT_TYPE_EXT = {
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
    "video/x-matroska": "mkv",
    "video/x-msvideo": "avi",
    "video/mpeg": "mpeg",
    "video/3gpp": "3gp",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/flac": "flac",
    "audio/aac": "aac",
}
_GENERIC_CONTENT_TYPES = {"application/octet-stream", "binary/octet-stream", "application/ogg"}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_USER_AGENT = "Mozilla/5.0 (compatible; mediabot/1.0)"
_CHUNK_BYTES = 256 * 1024
_MAX_ATTEMPTS = 3
ProgressCallback = Callable[[ProgressUpdate], Awaitable[None]]


def looks_like_direct_url(url: str) -> bool:
    """Cheap heuristic: only probe URLs whose path ends in a media extension.

    Platform URLs (YouTube, SoundCloud, ...) never end in a media extension, so
    they are not probed at all and pay zero extra latency.
    """
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return False
    suffix = path.rsplit("/", 1)[-1].rsplit(".", 1)
    return len(suffix) == 2 and suffix[1] in _MEDIA_EXTS


@dataclass(frozen=True, slots=True)
class DirectInfo:
    url: str
    content_type: str
    filesize: int | None
    ext: str  # with leading dot
    accepts_ranges: bool


class PublicOnlyResolver(AbstractResolver):
    """aiohttp resolver that validates every resolved address is public.

    The connection is opened to the exact IP returned here, so a DNS answer
    cannot change between the validation and the TCP connect (DNS pinning).
    """

    def __init__(self, guard: object | None = None) -> None:
        self._guard = guard

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[ResolveResult]:
        canonical = validate_host(host)  # raises for private/local/invalid names
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(canonical, port, type=socket.SOCK_STREAM)
        results: list[ResolveResult] = []
        seen: set[str] = set()
        for fam, _type, _proto, _canon, sockaddr in infos:
            address = str(sockaddr[0])
            try:
                ip = ipaddress.ip_address(address)
            except ValueError as exc:
                raise OSError("resolver returned an invalid address") from exc
            if not is_public_ip(ip):
                raise OSError("host resolves to a non-public address")
            if address in seen:
                continue
            seen.add(address)
            results.append({
                "hostname": host,
                "host": address,
                "port": port,
                "family": fam,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            })
        if not results:
            raise OSError("DNS returned no addresses")
        return results

    async def close(self) -> None:  # pragma: no cover - nothing to release
        return None


class DirectDownloader:
    """Probe + stream-download direct media URLs safely."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.probe_count = 0
        self.download_count = 0

    # ------------------------------------------------------------------
    # low-level request helpers
    # ------------------------------------------------------------------
    def _session(self, *, sock_timeout: float) -> aiohttp.ClientSession:
        connector = aiohttp.TCPConnector(
            resolver=PublicOnlyResolver(),
            limit=8,
            use_dns_cache=False,
            force_close=False,
        )
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=sock_timeout, sock_read=sock_timeout)
        return aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            headers={"User-Agent": _USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"},
            trust_env=False,
            auto_decompress=False,
        )

    async def _open(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        method: str,
        headers: dict[str, str] | None,
        guard: object,
    ) -> tuple[aiohttp.ClientResponse, str]:
        """Open a request following redirects with per-hop security checks."""
        current = normalize_url(url)
        max_redirects = self.settings.direct_max_redirects
        for hop in range(max_redirects + 1):
            await guard.validate(current)  # type: ignore[attr-defined]
            resp = await session.request(method, current, headers=headers, allow_redirects=False)
            if resp.status in _REDIRECT_STATUSES:
                location = resp.headers.get("Location")
                resp.release()
                if not location:
                    raise DownloadError("redirect response without Location header")
                if hop >= max_redirects:
                    raise DownloadError("too many redirects")
                current = urljoin(current, location)
                # Re-validate the redirect target statically (scheme/port/creds)
                # and on the next loop iteration via DNS.
                current = normalize_url(current)
                continue
            return resp, current
        raise DownloadError("too many redirects")  # pragma: no cover

    @staticmethod
    def _content_type(resp: aiohttp.ClientResponse) -> str:
        return (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()

    def _ext_for(self, content_type: str, url: str, content_disposition: str = "") -> str:
        if content_type in _CONTENT_TYPE_EXT:
            return "." + _CONTENT_TYPE_EXT[content_type]
        if content_disposition:
            name = content_disposition.split("filename=", 1)[-1].strip().strip('"').strip("'")
            if name:
                ext = safe_extension(Path(unquote(name)).suffix.lstrip("."), default="")
                if ext:
                    return ext
        path = urlsplit(url).path
        suffix = path.rsplit("/", 1)[-1].rsplit(".", 1)
        if len(suffix) == 2:
            ext = safe_extension(suffix[1], default="")
            if ext:
                return ext
        return ".bin"

    def _is_media_response(self, content_type: str, url: str) -> bool:
        if content_type.startswith(("video/", "audio/")):
            return True
        if content_type in _GENERIC_CONTENT_TYPES:
            # Only trust generic types when the URL path names a media file.
            path = urlsplit(url).path.lower()
            suffix = path.rsplit("/", 1)[-1].rsplit(".", 1)
            return len(suffix) == 2 and suffix[1] in _MEDIA_EXTS
        return False

    # ------------------------------------------------------------------
    # probe
    # ------------------------------------------------------------------
    async def probe(self, url: str, *, guard: object, token: CancellationToken | None = None) -> DirectInfo | None:
        """Return DirectInfo when the URL serves a media file directly."""
        timeout = float(self.settings.direct_probe_timeout_seconds)
        async with self._session(sock_timeout=timeout) as session:
            try:
                info = await self._probe_method(session, url, "HEAD", guard, token)
                if info is not None:
                    return info
            except (BlockedUrlError, InvalidUrlError, MediaUnavailableError):
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                pass
            # HEAD unsupported / missing metadata: one-byte Range GET.
            try:
                return await self._probe_method(session, url, "GET", guard, token, ranged=True)
            except (BlockedUrlError, InvalidUrlError, MediaUnavailableError):
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                return None

    async def _probe_method(
        self,
        session: aiohttp.ClientSession,
        url: str,
        method: str,
        guard: object,
        token: CancellationToken | None,
        *,
        ranged: bool = False,
    ) -> DirectInfo | None:
        if token is not None and token.cancelled:
            raise JobCancelledError("probe cancelled")
        headers = {"Range": "bytes=0-0"} if ranged else None
        resp, final_url = await self._open(session, url, method=method, headers=headers, guard=guard)
        try:
            status = resp.status
            if status in (404, 410):
                exc = MediaUnavailableError(f"direct URL returned HTTP {status}")
                exc.http_status = status  # type: ignore[attr-defined]
                raise exc
            if status not in (200, 206):
                # 403/405/501/5xx: let the caller fall back to yt-dlp.
                return None
            content_type = self._content_type(resp)
            if not self._is_media_response(content_type, final_url):
                return None
            total: int | None = None
            content_range = resp.headers.get("Content-Range") or ""
            if "/" in content_range:
                tail = content_range.rsplit("/", 1)[-1].strip()
                if tail.isdigit():
                    total = int(tail)
            if total is None:
                raw_len = resp.headers.get("Content-Length")
                if raw_len and raw_len.isdigit():
                    candidate = int(raw_len)
                    # A ranged response's Content-Length is just the slice.
                    total = candidate if not ranged else None
            if total is not None and total <= 0:
                return None
            accepts_ranges = "bytes" in (resp.headers.get("Accept-Ranges") or "").lower() or status == 206
            ext = self._ext_for(content_type, final_url, resp.headers.get("Content-Disposition") or "")
            self.probe_count += 1
            return DirectInfo(
                url=url, content_type=content_type, filesize=total, ext=ext, accepts_ranges=accepts_ranges
            )
        finally:
            resp.close()

    async def analyze(self, url: str, *, guard: object, trace: JobTrace | None = None) -> MediaInfo | None:
        info = await self.probe(url, guard=guard)
        if info is None:
            return None
        ext_no_dot = info.ext.lstrip(".")
        fmt = MediaFormat(format_id="direct", ext=ext_no_dot, filesize=info.filesize)
        has_video = info.content_type.startswith("video/") or ext_no_dot in VIDEO_EXTS
        has_audio = (
            info.content_type.startswith("audio/")
            or ext_no_dot in AUDIO_EXTS
            or has_video
        )
        title = "media"
        try:
            name = Path(unquote(urlsplit(info.url).path)).name
            if name:
                title = sanitize_filename(Path(name).stem, fallback="media", max_length=120)
        except Exception:
            pass
        return MediaInfo(
            url=info.url,
            extractor="Direct",
            title=title,
            uploader=None,
            duration=None,
            is_live=False,
            formats=(fmt,),
            heights=(),
            best_height=None,
            has_video=has_video,
            has_audio=has_audio,
            direct=True,
            content_type=info.content_type,
            filesize=info.filesize,
            source_ext=ext_no_dot,
        )

    # ------------------------------------------------------------------
    # download
    # ------------------------------------------------------------------
    async def download(
        self,
        url: str,
        workdir: Path,
        *,
        guard: object,
        max_bytes: int,
        token: CancellationToken,
        progress_cb: ProgressCallback,
        progress_label: str | None = None,
        trace: JobTrace | None = None,
        filename_hint: str | None = None,
    ) -> Path:
        workdir.mkdir(parents=True, exist_ok=True)

        async def transfer() -> Path:
            timeout = float(self.settings.ytdlp_socket_timeout_seconds)
            async with self._session(sock_timeout=timeout) as session:
                for attempt in range(_MAX_ATTEMPTS):
                    token.raise_if_cancelled()
                    existing = next(workdir.glob("direct*.part"), None)
                    try:
                        return await self._download_once(
                            session, url, workdir, guard=guard, max_bytes=max_bytes, token=token,
                            progress_cb=progress_cb, progress_label=progress_label, trace=trace,
                            resume_from=existing, filename_hint=filename_hint,
                        )
                    except (aiohttp.ClientError, TimeoutError, OSError, DownloadError) as exc:
                        status = getattr(exc, "http_status", None)
                        if attempt + 1 == _MAX_ATTEMPTS or (status is not None and 400 <= status < 500):
                            raise DownloadError(f"direct download failed: {type(exc).__name__}") from exc
                        await asyncio.sleep(0.4 * (attempt + 1))
            raise DownloadError("direct download exhausted retries")

        # A single cancellation race covers DNS, response headers, reads and backoff.
        task = asyncio.create_task(transfer())
        cancelled = asyncio.create_task(token.wait())
        try:
            async with asyncio.timeout(self.settings.download_timeout_seconds):
                done, _ = await asyncio.wait({task, cancelled}, return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    return task.result()
                raise JobCancelledError("download cancelled")
        except TimeoutError as exc:
            raise DownloadTimeoutError("direct download deadline exceeded") from exc
        finally:
            task.cancel()
            cancelled.cancel()
            await asyncio.gather(task, cancelled, return_exceptions=True)
            for part in workdir.glob("direct*.part"):
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    logger.warning("could not remove direct download partial file")

    async def _download_once(
        self,
        session: aiohttp.ClientSession,
        url: str,
        workdir: Path,
        *,
        guard: object,
        max_bytes: int,
        token: CancellationToken,
        progress_cb: ProgressCallback,
        progress_label: str | None,
        trace: JobTrace | None,
        resume_from: Path | None,
        filename_hint: str | None,
    ) -> Path:
        resume_offset = resume_from.stat().st_size if resume_from is not None else 0
        headers: dict[str, str] = {}
        if resume_offset > 0:
            headers["Range"] = f"bytes={resume_offset}-"
        resp, final_url = await self._open(session, url, method="GET", headers=headers, guard=guard)
        edit: asyncio.Future[None] | None = None
        try:
            status = resp.status
            if status in (404, 410):
                exc = MediaUnavailableError(f"direct URL returned HTTP {status}")
                exc.http_status = status  # type: ignore[attr-defined]
                raise exc
            if status == 416 and resume_from is not None:
                # Server rejected the resume range: restart from scratch.
                resume_from.unlink(missing_ok=True)
                raise DownloadError("range not satisfiable; retrying")
            if status >= 500:
                raise DownloadError(f"server error HTTP {status}")
            if status not in (200, 206):
                failure = DownloadError(f"direct download failed with HTTP {status}")
                failure.http_status = status  # type: ignore[attr-defined]
                raise failure
            content_type = self._content_type(resp)
            if not self._is_media_response(content_type, final_url):
                raise DownloadError(f"unexpected content type: {content_type or 'unknown'}")

            append = status == 206 and resume_offset > 0
            total = resp.content_length
            if status == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", resp.headers.get("Content-Range", ""), re.I)
                if not match or int(match[1]) != resume_offset or int(match[2]) + 1 != int(match[3]):
                    if resume_from is not None:
                        resume_from.unlink(missing_ok=True)
                    raise DownloadError("inconsistent partial response; restarting")
                total = int(match[3])
            if total is not None and total > max_bytes:
                raise FileTooLargeError(
                    f"direct file is {total} bytes, above the limit of {max_bytes} bytes"
                )

            ext = filename_hint or self._ext_for(content_type, final_url, resp.headers.get("Content-Disposition") or "")
            if not ext.startswith("."):
                ext = "." + ext
            target = workdir / f"direct{ext}"
            part = workdir / f"direct{ext}.part"
            if resume_from is not None and resume_from != part:
                resume_from.unlink(missing_ok=True)
                if append:
                    raise DownloadError("resume target changed; restarting")
            if not append:
                resume_offset = 0
            written = resume_offset
            mode = "ab" if append else "wb"
            last_emit = 0.0
            speed_window_start = time.monotonic()
            speed_window_bytes = 0
            speed = 0.0
            with part.open(mode) as handle:
                async for data in resp.content.iter_chunked(_CHUNK_BYTES):
                    token.raise_if_cancelled()
                    if trace is not None and written == resume_offset:
                        trace.mark("first_byte_at")
                    written += len(data)
                    if written > max_bytes:
                        raise FileTooLargeError(
                            f"direct download exceeded the limit of {max_bytes} bytes"
                        )
                    handle.write(data)
                    if trace is not None:
                        trace.add("network_download_bytes", len(data))
                    now = time.monotonic()
                    speed_window_bytes += len(data)
                    if now - speed_window_start >= 0.5:
                        speed = speed_window_bytes / (now - speed_window_start)
                        speed_window_start = now
                        speed_window_bytes = 0
                    # Only one edit may be in flight. Slow Telegram calls must not
                    # stall reads or accumulate an unbounded backlog of updates.
                    if now - last_emit >= 0.25 and (edit is None or edit.done()):
                        if edit is not None:
                            edit.result()
                        last_emit = now
                        percent = None
                        if total and total > 0:
                            percent = max(0.0, min(100.0, written / total * 100.0))
                        eta = int((total - written) / speed) if (total and speed > 0 and written < total) else None
                        update = ProgressUpdate(
                            phase="downloading",
                            percent=percent,
                            downloaded_bytes=written,
                            total_bytes=total,
                            speed=speed or None,
                            eta=eta,
                            label=progress_label,
                        )
                        edit = asyncio.ensure_future(progress_cb(update))
            if edit is not None:
                await edit
            if total is not None and written != total:
                raise DownloadError(f"incomplete download: {written}/{total} bytes")
            if written <= 0:
                raise DownloadError("downloaded file is empty")
            token.raise_if_cancelled()
            part.replace(target)
            self.download_count += 1
            return target
        finally:
            resp.close()
            if edit is not None:
                edit.cancel()
                await asyncio.gather(edit, return_exceptions=True)
