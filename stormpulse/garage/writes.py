"""Garage's own numbers for a writes reading: the half of the reader that asks Garage.

``take_reading`` fetches; the ``parse_*`` functions are pure over Garage's JSON
and ``/metrics`` text. One reading holds raw cumulative counters with the
monotonic time they were read; ``rates`` turns two readings into service numbers.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from stormpulse.garage import admin_api, histograms
from stormpulse.garage.config import (
    GarageConfig,
    read_garage_toml,
    resolve_host_token_path,
)
from stormpulse.garage.state import stamp_now
from stormpulse.garage.writes_blocks import (
    TIMEOUT_SECONDS,
    GarageNodeStats,
    GarageWriteService,
    GarageWritesFailure,
)

# S3 endpoints that write object data (``api_endpoint`` label, garage
# src/api/s3/router.rs). Deletes are left out: fast, and not what fills a disk.
S3_WRITE_ENDPOINTS = frozenset(
    {
        "PutObject",
        "UploadPart",
        "CopyObject",
        "UploadPartCopy",
        "PostObject",
        "CompleteMultipartUpload",
    }
)

# S3 endpoints that delete (same label). One DeleteObjects request can name many keys.
S3_DELETE_ENDPOINTS = frozenset({"DeleteObject", "DeleteObjects"})

Part = Literal["node_stats", "workers", "metrics", "garage_toml"]
Reason = Literal[
    admin_api.FetchFailure,
    Literal["not_configured", "bad_body", "unsupported", "node_error", "unreadable"],
]
MerkleState = Literal["disabled", "empty", "draining", "stalled", "accumulating"]
# Busy worker names kept in a reading; the count is kept whole.
BUSY_WORKER_NAMES_MAX = 8


@dataclass(frozen=True, slots=True)
class Histogram:
    """One cumulative histogram, summed over its series: seconds, as Garage records."""

    count: int
    sum_seconds: float
    # Per bucket, finite bounds only: the +Inf bucket is ``count`` less their sum.
    buckets: histograms.Buckets


@dataclass(frozen=True, slots=True)
class Counters:
    """The raw cumulative ``/metrics`` values a write rate needs, and when they were read."""

    monotonic: float
    s3_write: Histogram
    s3_write_errors: int
    bytes_written: int
    block_write: Histogram
    metadata_put: Histogram
    # Delete requests answered, failed ones included (Garage counts every request).
    s3_deletes: int


@dataclass(frozen=True, slots=True)
class DeleteLoad:
    """Deletes between two readings, and how the GC todo and resync queue moved
    beside them. Not wire: the table and ``health`` read it. A number is None when
    its part was unread or its counter went back. Queue moves are net of what the
    workers cleared, and writes add to both queues too."""

    deletes_per_minute: float | None
    gc_per_minute: float | None
    resync_per_minute: float | None

    @property
    def gc_per_delete(self) -> float | None:
        """GC todo growth per delete request; None unless both are above 0."""
        d, g = self.deletes_per_minute, self.gc_per_minute
        return g / d if d and g and d > 0 and g > 0 else None


@dataclass(frozen=True, slots=True)
class WritesReading:
    """One look at Garage. A part that failed is None and named in ``failed``."""

    taken_at: str
    stats: GarageNodeStats | None
    busy_workers: int | None
    counters: Counters | None
    merkle_disabled: bool | None
    failed: tuple[GarageWritesFailure, ...] = ()
    busy_worker_names: tuple[str, ...] = ()

    def reason(self, part: Part) -> str | None:
        """Why *part* is None, or None when it was read."""
        return next((f.reason for f in self.failed if f.part == part), None)

    def busy_workers_note(self) -> str | None:
        """``busy workers: ...`` by Garage's names, or None when unread or unnamed."""
        if self.busy_workers == 0:
            return "busy workers: none"
        if self.busy_workers is None or not self.busy_worker_names:
            return None
        more = self.busy_workers - len(self.busy_worker_names)
        tail = f" and {more} more" if more > 0 else ""
        return f"busy workers: {', '.join(self.busy_worker_names)}{tail}"


# ---- parse: pure over Garage's own shapes ----


def parse_node_statistics(data: object) -> GarageNodeStats | Reason:
    """``MultiResponse<LocalGetNodeStatisticsResponse>`` for ``node=self`` (garage
    src/api/admin/api.rs). ``tableStats`` arrived in v2.3.0; older is ``unsupported``."""
    node = _only_success(data)
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return "bad_body"
    tables = node.get("tableStats")
    block = node.get("blockManagerStats")
    if tables is None or block is None:
        return "unsupported"
    if not (isinstance(tables, list) and isinstance(block, dict)):
        return "bad_body"
    rows = [t for t in tables if isinstance(t, dict)]
    try:
        return GarageNodeStats(
            items=sum(int(t["items"]) for t in rows),
            merkle_queue=sum(int(t["merkleQueueLen"]) for t in rows),
            insert_queue=sum(int(t["insertQueueLen"]) for t in rows),
            gc_queue=sum(int(t["gcQueueLen"]) for t in rows),
            resync_queue=int(block["resyncQueueLen"]),
            resync_errors=int(block["resyncErrors"]),
        )
    except (KeyError, TypeError, ValueError):
        return "bad_body"


def parse_busy_workers(data: object) -> tuple[int, tuple[str, ...]] | Reason:
    """``MultiResponse<LocalListWorkersResponse>`` asked with ``busyOnly``: Garage
    already filtered to busy and throttled workers (src/api/admin/worker.rs). The
    count, and ``WorkerInfoResp.name`` of the first few by id (Garage's order is a
    hash map's)."""
    workers = _only_success(data)
    if isinstance(workers, str):
        return workers
    if not isinstance(workers, list):
        return "bad_body"
    named = sorted(
        (w["id"], w["name"])
        for w in workers
        if isinstance(w, dict)
        and isinstance(w.get("id"), int)
        and isinstance(w.get("name"), str)
    )
    return len(workers), tuple(n for _, n in named[:BUSY_WORKER_NAMES_MAX])


def _only_success(data: object) -> dict[str, object] | list[object] | Reason:
    """The one node's answer in a ``node=self`` ``MultiResponse``."""
    if not isinstance(data, dict):
        return "bad_body"
    success = data.get("success")
    if not isinstance(success, dict):
        return "bad_body"
    if len(success) != 1:
        return "node_error" if data.get("error") else "bad_body"
    (answer,) = success.values()
    return answer if isinstance(answer, dict | list) else "bad_body"


_SAMPLE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+)")
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')
_WANTED = (
    "api_s3_request_duration_",
    "api_s3_error_counter",
    "block_bytes_written",
    "block_write_duration_",
    "table_put_request_duration_",
)


def parse_metrics(text: str, *, monotonic: float) -> Counters | Reason:
    """Garage's Prometheus text (names: garage src/garage/server.rs exporter, no
    ``_total`` suffix). A series Garage has not recorded yet is absent, so it reads 0."""
    samples = list(_samples(text))
    if not samples:
        return "bad_body"
    s3 = [
        (n, lb, v)
        for n, lb, v in samples
        if lb.get("api_endpoint") in S3_WRITE_ENDPOINTS
    ]
    return Counters(
        monotonic=monotonic,
        s3_write=_histogram(s3, "api_s3_request_duration"),
        s3_write_errors=int(sum(v for n, _, v in s3 if n == "api_s3_error_counter")),
        bytes_written=int(sum(v for n, _, v in samples if n == "block_bytes_written")),
        block_write=_histogram(samples, "block_write_duration"),
        metadata_put=_histogram(samples, "table_put_request_duration"),
        s3_deletes=int(
            sum(
                v
                for n, lb, v in samples
                if n == "api_s3_request_duration_count"
                and lb.get("api_endpoint") in S3_DELETE_ENDPOINTS
            )
        ),
    )


def _samples(text: str) -> Iterable[tuple[str, dict[str, str], float]]:
    for line in text.splitlines():
        if not line.startswith(_WANTED):
            continue
        m = _SAMPLE.match(line)
        if m is None:
            continue
        try:
            value = float(m.group(3))
        except ValueError:
            continue
        yield m.group(1), dict(_LABEL.findall(m.group(2) or "")), value


def _histogram(
    samples: Iterable[tuple[str, dict[str, str], float]], family: str
) -> Histogram:
    """Sum every series of *family*; all share Garage's one set of boundaries. The
    cumulative ``le`` counts become per-bucket counts here, at the parse edge."""
    count, total, buckets = 0.0, 0.0, dict[float, float]()
    for name, labels, value in samples:
        if name == f"{family}_count":
            count += value
        elif name == f"{family}_sum":
            total += value
        elif name == f"{family}_bucket" and labels.get("le", "+Inf") != "+Inf":
            le = float(labels["le"])
            buckets[le] = buckets.get(le, 0.0) + value
    cumulative = tuple((le, int(c)) for le, c in sorted(buckets.items()))
    return Histogram(int(count), total, histograms.per_bucket(cumulative))


def parse_garage_toml(raw: dict[str, object]) -> bool:
    """``disable_merkle_updater``, top-level, default false (garage src/util/config.rs)."""
    return raw.get("disable_merkle_updater") is True


# ---- rates: between two readings, never inside one ----


def rates(before: WritesReading, after: WritesReading) -> GarageWriteService | None:
    """Service numbers over the real time between the two readings' counters;
    None when either lacks counters or no time passed."""
    if before.counters is None or after.counters is None:
        return None
    a, b = before.counters, after.counters
    elapsed = b.monotonic - a.monotonic
    if elapsed <= 0:
        return None

    def per(x: int, y: int, unit: float) -> float | None:
        return (y - x) / elapsed * unit if y >= x else None

    return GarageWriteService(
        elapsed_seconds=elapsed,
        s3_writes_per_minute=per(a.s3_write.count, b.s3_write.count, 60.0),
        s3_write_errors_per_minute=per(a.s3_write_errors, b.s3_write_errors, 60.0),
        s3_write_mean_ms=_mean_ms(a.s3_write, b.s3_write),
        s3_write_high_ms=_high_ms(a.s3_write, b.s3_write),
        bytes_written_per_second=per(a.bytes_written, b.bytes_written, 1.0),
        block_write_mean_ms=_mean_ms(a.block_write, b.block_write),
        block_write_high_ms=_high_ms(a.block_write, b.block_write),
        metadata_write_mean_ms=_mean_ms(a.metadata_put, b.metadata_put),
        metadata_write_high_ms=_high_ms(a.metadata_put, b.metadata_put),
    )


def delete_load(
    before: WritesReading, after: WritesReading, elapsed_seconds: float
) -> DeleteLoad:
    """Deletes over the counters' own gap; queue moves over *elapsed_seconds*, the
    real time between the two readings (queue lengths carry no time of their own)."""
    deletes = None
    a, b = before.counters, after.counters
    if a is not None and b is not None and b.monotonic > a.monotonic:
        if b.s3_deletes >= a.s3_deletes:
            deletes = (b.s3_deletes - a.s3_deletes) / (b.monotonic - a.monotonic) * 60
    gc = resync = None
    if before.stats is not None and after.stats is not None and elapsed_seconds > 0:
        per = 60 / elapsed_seconds
        gc = (after.stats.gc_queue - before.stats.gc_queue) * per
        resync = (after.stats.resync_queue - before.stats.resync_queue) * per
    return DeleteLoad(deletes, gc, resync)


def merkle_state(
    before: WritesReading | None, after: WritesReading
) -> MerkleState | None:
    """The Merkle queue between two readings. ``disabled`` is garage.toml's word, not
    the queue's. ``empty`` is 0 at both readings; unmoving above 0 is ``stalled``."""
    if after.merkle_disabled:
        return "disabled"
    if before is None or before.stats is None or after.stats is None:
        return None
    a, b = before.stats.merkle_queue, after.stats.merkle_queue
    if a == 0 and b == 0:
        return "empty"
    if b < a:
        return "draining"
    return "accumulating" if b > a else "stalled"


def _mean_ms(a: Histogram, b: Histogram) -> float | None:
    n = b.count - a.count
    return (b.sum_seconds - a.sum_seconds) / n * 1000.0 if n > 0 else None


def _high_ms(a: Histogram, b: Histogram) -> float | None:
    """The gap's high percentile; None with no requests, past Garage's last finite
    bound, or across a restart."""
    n = b.count - a.count
    if n <= 0:
        return None
    high = histograms.quantile(histograms.gap(a.buckets, b.buckets), total=n)
    return None if high is None else high * 1000.0


# ---- fetch: the half that asks Garage ----


def take_reading(
    config: GarageConfig,
    *,
    timeout: float = TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> WritesReading:
    """Ask Garage once for every part. Each call has *timeout*; a part that fails
    is None with its reason, the rest still filled. Never raises on Garage's answer."""
    taken_at = stamp_now()
    failed: list[GarageWritesFailure] = []

    def keep[T](part: Part, got: T | Reason) -> T | None:
        if isinstance(got, str):
            failed.append(GarageWritesFailure(part, cast(Reason, got)))
            return None
        return got

    toml = read_garage_toml(config.config_path)
    merkle_disabled = keep(
        "garage_toml", toml if isinstance(toml, str) else parse_garage_toml(toml)
    )
    if config.admin_url and config.admin_token:
        ask = _Asker(config, timeout)
        stats = keep("node_stats", ask.node_stats())
        busy, names = keep("workers", ask.busy_workers()) or (None, ())
        counters = keep(
            "metrics", ask.metrics(_metrics_token(config.config_path, toml), clock)
        )
    else:
        stats = busy = counters = None
        names = ()
        failed.extend(
            GarageWritesFailure(p, "not_configured")
            for p in ("node_stats", "workers", "metrics")
        )
    return WritesReading(
        taken_at=taken_at,
        stats=stats,
        busy_workers=busy,
        counters=counters,
        merkle_disabled=merkle_disabled,
        failed=tuple(failed),
        busy_worker_names=names,
    )


class _Asker:
    """The admin calls of one reading, each under the same timeout."""

    def __init__(self, config: GarageConfig, timeout: float) -> None:
        self._url = config.admin_url
        self._token = config.admin_token
        self._timeout = timeout

    def node_stats(self) -> GarageNodeStats | Reason:
        return self._json(
            "GET", "/v2/GetNodeStatistics?node=self", parse_node_statistics
        )

    def busy_workers(self) -> tuple[int, tuple[str, ...]] | Reason:
        return self._json(
            "POST", "/v2/ListWorkers?node=self", parse_busy_workers, {"busyOnly": True}
        )

    def _json[T](
        self,
        method: str,
        path: str,
        parse: Callable[[object], T | Reason],
        payload: object = None,
    ) -> T | Reason:
        body = None if payload is None else json.dumps(payload).encode()
        text, why = admin_api.fetch(
            admin_url=self._url,
            token=self._token,
            method=method,
            path=path,
            timeout=self._timeout,
            body=body,
        )
        if text is None:
            return why or "unreachable"
        try:
            return parse(json.loads(text))
        except json.JSONDecodeError:
            return "bad_body"

    def metrics(self, token: str, clock: Callable[[], float]) -> Counters | Reason:
        before = clock()
        text, why = admin_api.fetch(
            admin_url=self._url,
            token=token or self._token,
            method="GET",
            path="/metrics",
            timeout=self._timeout,
        )
        if text is None:
            return why or "unreachable"
        # Garage gathers mid-request: the midpoint is the counters' best time.
        return parse_metrics(text, monotonic=(before + clock()) / 2)


def _metrics_token(config_path: Path, toml: dict[str, object] | Reason) -> str:
    """garage.toml's metrics token when it sets one, inline or in a host-readable
    file; "" sends the admin token, which Garage ignores when none is set."""
    admin = toml.get("admin") if isinstance(toml, dict) else None
    if not isinstance(admin, dict):
        return ""
    inline = admin.get("metrics_token")
    if isinstance(inline, str) and inline:
        return inline
    raw = admin.get("metrics_token_file")
    found = resolve_host_token_path(config_path, raw if isinstance(raw, str) else "")
    try:
        return Path(found).read_text(encoding="utf-8").strip() if found else ""
    except OSError:
        return ""
