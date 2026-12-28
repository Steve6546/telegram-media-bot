"""Per-job structured timing, throughput and resource telemetry.

Every job gets one summary line (``job_summary``) plus one line per stage
(``job_stage``). All durations use ``time.monotonic``. Resource usage covers
the bot process *and its whole process tree* (yt-dlp / FFmpeg / FFprobe),
sampled periodically so short peaks are not missed.

Units are explicit:
* ``*_mb_s``  = megabytes per second (bytes / 1_000_000 / seconds)
* ``*_mbps``  = megabits per second  (bytes * 8 / 1_000_000 / seconds)

Full URLs, titles, file names and tokens are never logged.
"""
from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import psutil

from .security import hash_user_id

logger = logging.getLogger("mediabot.telemetry")

_MB = 1024 * 1024
_MB_DEC = 1_000_000


def make_user_key(user_id: int, salt: str) -> str:
    """Stable, non-reversible short user identifier for logs."""
    return "u:" + hash_user_id(user_id, salt)[:8]


@dataclass(slots=True)
class StageRecord:
    name: str
    started_at: float
    ended_at: float
    ok: bool = True

    @property
    def duration_ms(self) -> float:
        return (self.ended_at - self.started_at) * 1000.0


def _fmt_ms(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}"


def _fmt_num(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


class JobTrace:
    """Collects lifecycle timestamps, stage durations, throughput and resources."""

    SAMPLE_INTERVAL = 0.5

    def __init__(self, *, job_id: str, user_key: str, kind: str, sample_resources: bool = True) -> None:
        self.job_id = job_id
        self.user_key = user_key
        self.kind = kind
        self.started = time.monotonic()
        self.stages: list[StageRecord] = []
        self.marks: dict[str, float] = {"job_created_at": self.started}
        self.counters: dict[str, float] = {}
        self.bytes = 0  # backward-compatible alias of download_bytes
        self._proc: psutil.Process | None = None
        self._start_rss = 0
        self._start_cpu = 0.0
        self._peak_tree_rss = 0
        self._peak_children = 0
        self._tree_cpu_start = 0.0
        self._tree_cpu_peak = 0.0
        self._stop = threading.Event()
        self._sampler: threading.Thread | None = None
        self._sampler_lock = threading.Lock()
        try:
            self._proc = psutil.Process()
            self._start_rss = self._proc.memory_info().rss
            self._start_cpu = self._cpu_times(self._proc)
            self._peak_tree_rss = self._start_rss
            self._tree_cpu_start = self._tree_cpu()
            self._tree_cpu_peak = self._tree_cpu_start
        except Exception:  # pragma: no cover - psutil unavailable/restricted
            self._proc = None
        if sample_resources and self._proc is not None:
            self._sampler = threading.Thread(
                target=self._sample_loop, name=f"mediabot-trace-{job_id}", daemon=True
            )
            self._sampler.start()

    # -- resource sampling ------------------------------------------------
    @staticmethod
    def _cpu_times(proc: psutil.Process) -> float:
        try:
            t = proc.cpu_times()
            return float(t.user + t.system)
        except Exception:
            return 0.0

    def _tree_cpu(self) -> float:
        if self._proc is None:
            return 0.0
        total = self._cpu_times(self._proc)
        try:
            for child in self._proc.children(recursive=True):
                total += self._cpu_times(child)
        except Exception:
            pass
        return total

    def _sample_once(self) -> None:
        if self._proc is None:
            return
        try:
            rss = self._proc.memory_info().rss
            cpu = self._cpu_times(self._proc)
        except Exception:
            return
        children = 0
        try:
            for child in self._proc.children(recursive=True):
                children += 1
                try:
                    rss += child.memory_info().rss
                    cpu += self._cpu_times(child)
                except Exception:
                    continue
        except Exception:
            pass
        with self._sampler_lock:
            if rss > self._peak_tree_rss:
                self._peak_tree_rss = rss
            if children > self._peak_children:
                self._peak_children = children
            if cpu > self._tree_cpu_peak:
                self._tree_cpu_peak = cpu

    def _sample_loop(self) -> None:
        while not self._stop.is_set():
            self._sample_once()
            self._stop.wait(self.SAMPLE_INTERVAL)

    def _stop_sampler(self) -> None:
        self._stop.set()
        if self._sampler is not None and self._sampler.is_alive():
            self._sampler.join(timeout=0.5)

    # -- recording --------------------------------------------------------
    def mark(self, name: str, *, at: float | None = None, overwrite: bool = False) -> None:
        if overwrite or name not in self.marks:
            self.marks[name] = time.monotonic() if at is None else at

    def add(self, name: str, value: float) -> None:
        if value is None:
            return
        self.counters[name] = self.counters.get(name, 0.0) + float(value)

    def add_bytes(self, count: int) -> None:
        if count and count > 0:
            self.counters["download_bytes"] = self.counters.get("download_bytes", 0.0) + int(count)
            self.bytes = int(self.counters["download_bytes"])

    @contextlib.contextmanager
    def stage(self, name: str) -> Iterator[None]:
        t0 = time.monotonic()
        self.mark(f"{name}_started_at")
        ok = True
        try:
            yield
        except BaseException:
            ok = False
            raise
        finally:
            t1 = time.monotonic()
            self.mark(f"{name}_completed_at", at=t1)
            self.stages.append(StageRecord(name, t0, t1, ok))
            logger.info(
                "job_stage job_id=%s user=%s kind=%s stage=%s duration_ms=%.0f ok=%s",
                self.job_id, self.user_key, self.kind, name, (t1 - t0) * 1000.0, ok,
            )

    # -- metrics ----------------------------------------------------------
    def _stage_ms(self, name: str) -> float | None:
        records = [s for s in self.stages if s.name == name]
        if not records:
            return None
        return sum(r.duration_ms for r in records)

    def metrics(self, *, outcome: str, reason: str = "-", detail: str = "") -> dict[str, Any]:
        now = time.monotonic()
        marks = self.marks
        created = marks.get("job_created_at", self.started)
        worker_started = marks.get("worker_started_at")
        queue_wait_ms = (worker_started - created) * 1000.0 if worker_started is not None else None
        menu_end = marks.get("menu_completed_at")
        received = marks.get("received_at")
        menu_ms = (menu_end - received) * 1000 if menu_end is not None and received is not None else None

        download_ms = self._stage_ms("download")
        download_bytes = self.counters.get("download_bytes", self.counters.get("network_download_bytes"))
        download_mb_s = None
        download_mbps = None
        if download_ms and download_bytes is not None and download_ms > 0:
            seconds = download_ms / 1000.0
            download_mb_s = download_bytes / _MB_DEC / seconds
            download_mbps = download_bytes * 8 / _MB_DEC / seconds

        dl_started = marks.get("download_started_at")
        first_byte = marks.get("first_byte_at")
        ttfb_ms = (first_byte - dl_started) * 1000.0 if (first_byte is not None and dl_started is not None) else None

        probe_ms = self._stage_ms("probe")
        conversion_ms = self._stage_ms("convert")
        media_s = self.counters.get("media_duration_s")
        speed_ratio = None
        if conversion_ms and conversion_ms > 0 and media_s:
            speed_ratio = media_s / (conversion_ms / 1000.0)

        upload_ms = self._stage_ms("upload")
        upload_bytes = self.counters.get("upload_bytes")
        upload_mb_s = None
        upload_mbps = None
        if upload_ms and upload_bytes is not None and upload_ms > 0:
            seconds = upload_ms / 1000.0
            upload_mb_s = upload_bytes / _MB_DEC / seconds
            upload_mbps = upload_bytes * 8 / _MB_DEC / seconds

        rss_delta_mb = 0.0
        parent_cpu_ms = 0.0
        if self._proc is not None:
            try:
                rss_delta_mb = (self._proc.memory_info().rss - self._start_rss) / _MB
                parent_cpu_ms = max(0.0, (self._cpu_times(self._proc) - self._start_cpu) * 1000.0)
            except Exception:  # pragma: no cover
                pass

        peak_tree_rss_mb = (self._peak_tree_rss / _MB) if self._peak_tree_rss else 0.0
        tree_cpu_ms = max(0.0, (self._tree_cpu_peak - self._tree_cpu_start) * 1000.0)

        return {
            "outcome": outcome,
            "reason": reason,
            "error_detail": detail,
            "total_ms": round((now - created) * 1000.0, 1),
            "analysis_wait_ms": self.counters.get("analysis_wait_ms"),
            "url_to_menu_ms": None if menu_ms is None else round(menu_ms, 1),
            "queue_wait_ms": None if queue_wait_ms is None else round(queue_wait_ms, 1),
            "spawn_ms": round(self.counters.get("spawn_ms", 0.0), 1) if self.counters.get("spawn_count") else None,
            "spawn_count": int(self.counters.get("spawn_count", 0)),
            "ttfb_ms": None if ttfb_ms is None else round(ttfb_ms, 1),
            "stages": {s.name: round(s.duration_ms, 1) for s in self.stages},
            "download_ms": None if download_ms is None else round(download_ms, 1),
            "download_bytes": int(download_bytes) if download_bytes is not None else 0,
            "download_mb_s": None if download_mb_s is None else round(download_mb_s, 3),
            "download_mbps": None if download_mbps is None else round(download_mbps, 3),
            "probe_ms": None if probe_ms is None else round(probe_ms, 1),
            "conversion_ms": None if conversion_ms is None else round(conversion_ms, 1),
            "media_duration_s": None if media_s is None else round(media_s, 2),
            "conversion_speed_ratio": None if speed_ratio is None else round(speed_ratio, 2),
            "upload_ms": None if upload_ms is None else round(upload_ms, 1),
            "upload_bytes": int(upload_bytes) if upload_bytes is not None else 0,
            "upload_mb_s": None if upload_mb_s is None else round(upload_mb_s, 3),
            "upload_mbps": None if upload_mbps is None else round(upload_mbps, 3),
            "peak_rss_mb": round(peak_tree_rss_mb, 1),
            "tree_cpu_ms": round(tree_cpu_ms, 1),
            "child_process_count": int(self._peak_children),
            "cleanup_ms": round(self.counters.get("cleanup_ms", 0.0), 1),
            "cpu_ms": round(parent_cpu_ms, 1),
            "rss_delta_mb": round(rss_delta_mb, 1),
        }

    def summary_line(self, *, outcome: str, reason: str = "-", detail: str = "") -> str:
        self._sample_once()
        m = self.metrics(outcome=outcome, reason=reason, detail=detail)
        stages = ",".join(f"{name}:{ms:.0f}" for name, ms in m["stages"].items())
        line = (
            f"job_summary job_id={self.job_id} user={self.user_key} kind={self.kind} "
            f"outcome={m['outcome']} total_ms={m['total_ms']:.0f} "
            f"queue_wait_ms={_fmt_ms(m['queue_wait_ms'])} stages=[{stages}] "
            f"analysis_wait_ms={_fmt_ms(m['analysis_wait_ms'])} url_to_menu_ms={_fmt_ms(m['url_to_menu_ms'])} "
            f"spawn_ms={_fmt_ms(m['spawn_ms'])} spawns={m['spawn_count']} ttfb_ms={_fmt_ms(m['ttfb_ms'])} "
            f"bytes={m['download_bytes']} download_mb_s={_fmt_num(m['download_mb_s'])} "
            f"download_mbps={_fmt_num(m['download_mbps'])} "
            f"probe_ms={_fmt_ms(m['probe_ms'])} convert_ms={_fmt_ms(m['conversion_ms'])} "
            f"media_s={_fmt_num(m['media_duration_s'])} speed_ratio={_fmt_num(m['conversion_speed_ratio'])} "
            f"upload_bytes={m['upload_bytes']} upload_mb_s={_fmt_num(m['upload_mb_s'])} "
            f"upload_mbps={_fmt_num(m['upload_mbps'])} "
            f"peak_rss_mb={m['peak_rss_mb']:.1f} tree_cpu_ms={m['tree_cpu_ms']:.0f} "
            f"children={m['child_process_count']} cleanup_ms={m['cleanup_ms']:.0f} "
            f"cpu_ms={m['cpu_ms']:.0f} rss_delta_mb={m['rss_delta_mb']:.1f} reason={m['reason']}"
        )
        if m["error_detail"]:
            line += f" detail={m['error_detail']}"
        return line

    def log_summary(self, *, outcome: str, reason: str = "-", detail: str = "") -> None:
        self._stop_sampler()
        logger.info(self.summary_line(outcome=outcome, reason=reason, detail=detail))

    def close(self) -> None:
        """Stop the resource sampler (use after metrics() in scripts/tests)."""
        self._stop_sampler()
