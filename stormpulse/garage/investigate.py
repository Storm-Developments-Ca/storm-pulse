"""The garage ``health`` Investigation (``stormpulse garage investigate health``).

Two writes readings ``READING_GAP_SECONDS`` apart, and Garage's own log for the
window. ``run_health`` fetches; ``judge_health`` is pure over what was fetched.
Readings are live only: a window that ends in the past judges the log alone.
"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from stormpulse.garage import writes
from stormpulse.garage.config import GarageConfig
from stormpulse.garage.writes import DeleteLoad, delete_load
from stormpulse.garage.writes_blocks import GarageWrites
from stormpulse.garage.writes_look import Look, Looker, remedy
from stormpulse.sdk.investigate import CaseFile, SuspectReport, Verdict, Window

TITLE = "garage write service, IO pressure, Merkle queue, deletes and shutdowns"
RECEIPT = (
    "earned 2026-12-04: a node's Merkle queue drained from 26,056 to 666 in 64 "
    "minutes while IO pressure held at 33 to 52, and the old health read none of it."
)

READING_GAP_SECONDS = 10.0
# /proc/pressure/io ``full avg60`` at or over this implicates IO pressure.
IO_PRESSURE_LIMIT = 10.0
# A Merkle queue over this is implicated, draining or not.
MERKLE_QUEUE_LIMIT = 100
# Delete requests a minute at or over this, beside implicated IO pressure, implicate
# the deletes. Receipt 2026-12-07: a node stalled at 26 a minute, ran at half speed at 10.
DELETES_PER_MINUTE_LIMIT = 10.0
# "Now" in the log is its last minutes: the delete rate is taken over them, and
# maintenance is beside the pressure only when its last line falls inside them.
RECENT_MINUTES = 10
_LOG_TIMEOUT_SECONDS = 30.0

# Garage's request line for a delete (src/api/common/generic_server.rs:170); the
# error line for the same request opens with "error" (:211, :217) and is not counted.
_DELETE_LINE = re.compile(
    r"generic_server: (?!error ).* (?:DELETE /\S*|POST /\S*[?&]delete\S*)$"
)

# Garage's whole-store maintenance, by its own log text: admin repair launches
# (src/api/admin/repair.rs:42-97), the scrub worker (src/block/repair.rs:318, :479)
# and metadata snapshots (src/model/snapshot.rs:57).
_MAINTENANCE = (
    ("Launching a full sync of tables", "table sync"),
    ("Repairing the ", "repair"),
    ("Rebalancing the stored blocks", "rebalance"),
    ("Sending command to scrub worker", "scrub"),
    ("now performing datastore scrub", "scrub"),
    ("Datastore scrub completed", "scrub"),
    ("Snapshotting metadata db", "snapshot"),
)
# The background runner's shutdown, exactly (src/util/background/worker.rs:154-167).
_DRAINED = "exited (last state:"
_SHUTDOWN_ENDS = (
    ("All workers exited peacefully", "graceful"),
    ("Some workers could not exit in time", "forced after 8 s"),
)

_LIVE_ONLY = "readings are live only"


@dataclass(frozen=True, slots=True)
class Readings:
    """Two looks, and what the later one reads against the earlier."""

    before: Look
    after: Look

    @property
    def writes(self) -> GarageWrites:
        return self.after.since(self.before)

    @property
    def elapsed_seconds(self) -> float:
        """Real seconds between the two, by the host half's clock."""
        return self.after.host.monotonic - self.before.host.monotonic

    @property
    def deletes(self) -> DeleteLoad:
        return delete_load(self.before.garage, self.after.garage, self.elapsed_seconds)


def run_health(
    config: GarageConfig,
    window: Window,
    *,
    looker: Looker | None = None,
    read_log: Callable[[GarageConfig, Window], list[str] | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> CaseFile:
    readings = None
    if window.until is None:
        looker = looker or Looker()
        before = looker.look(config)
        sleep(READING_GAP_SECONDS)
        readings = Readings(before, looker.look(config))
    log = (read_log or _read_log)(config, window)
    return judge_health(config, window, readings, log)


def judge_health(
    config: GarageConfig,
    window: Window,
    readings: Readings | None,
    log_lines: list[str] | None,
) -> CaseFile:
    """The case file. *readings* None means the window is past; *log_lines* None
    means the log could not be read."""
    io_pressure = _io_pressure(readings)
    reports = [_s3_service(readings), io_pressure]
    merkle = _merkle(config, readings)
    reports.append(merkle)
    reports.append(_delete_load(config, window, readings, log_lines, io_pressure))
    reports.append(_resync_errors(readings))
    reports.append(_maintenance(config, window, log_lines, [io_pressure, merkle]))
    reports.append(_shutdowns(config, window, log_lines))
    return CaseFile(
        investigation="health",
        title=TITLE,
        receipt=RECEIPT,
        window=window.label,
        reports=tuple(reports),
    )


# ---- judges ----


def _s3_service(r: Readings | None) -> SuspectReport:
    suspect = "S3 write service"
    if r is None:
        return _past(suspect)
    if r.after.garage.counters is None or r.before.garage.counters is None:
        return _missing_garage(suspect, r, "metrics")
    got = r.writes.service
    if got is None:
        return SuspectReport(
            suspect, Verdict.INCONCLUSIVE, "no time passed between the readings"
        )
    mbs = got.bytes_written_per_second
    evidence = (
        f"{_num(got.s3_writes_per_minute)} writes/min, "
        f"mean {_ms(got.s3_write_mean_ms)}, p95 {_ms(got.s3_write_high_ms)}, "
        f"{_num(None if mbs is None else mbs / 1e6)} MB/s, "
        f"errors {_num(got.s3_write_errors_per_minute)}/min; "
        f"metadata write mean {_ms(got.metadata_write_mean_ms)}, "
        f"block write mean {_ms(got.block_write_mean_ms)}"
    )
    return SuspectReport(
        suspect,
        Verdict.INCONCLUSIVE,
        evidence,
        detail="Evidence only: no limit is ruled for write latency yet. "
        "A dash is a gap with no writes, or a counter that went back (Garage restarted).",
    )


def _io_pressure(r: Readings | None) -> SuspectReport:
    suspect = "IO pressure"
    if r is None:
        return _past(suspect)
    host = r.after.host
    avg60 = host.io_full_avg60
    # Evidence only: which workers Garage calls busy. Nothing is judged from them.
    disks = "; ".join(filter(None, (_disks(r), r.after.garage.busy_workers_note())))
    if avg60 is None:
        reason = host.reason("pressure") or "unreadable"
        return SuspectReport(
            suspect,
            Verdict.INCONCLUSIVE,
            f"/proc/pressure/io not read: {reason}",
            detail="; ".join(filter(None, (remedy(reason), disks))),
            remedy="cat /proc/pressure/io",
        )
    verdict = Verdict.IMPLICATED if avg60 >= IO_PRESSURE_LIMIT else Verdict.CLEARED
    return SuspectReport(
        suspect,
        verdict,
        f"full avg60 {avg60:.1f}, avg10 {_num(host.io_full_avg10)} "
        f"(limit {IO_PRESSURE_LIMIT:g})",
        detail=disks,
    )


def _merkle(config: GarageConfig, r: Readings | None) -> SuspectReport:
    suspect = "Merkle queue"
    if r is None:
        return _past(suspect)
    before, after = r.before.garage, r.after.garage
    if after.merkle_disabled:
        return SuspectReport(
            suspect,
            Verdict.CLEARED,
            "the updater is off (disable_merkle_updater = true in garage.toml)",
            detail="No queue to judge.",
        )
    if before.stats is None or after.stats is None:
        return _missing_garage(suspect, r, "node_stats")
    a, b = before.stats.merkle_queue, after.stats.merkle_queue
    insert = (
        f"insert queue {before.stats.insert_queue:,} -> "
        f"{after.stats.insert_queue:,} (shown, not judged)"
    )
    if after.merkle_disabled is None:
        reason = after.reason("garage_toml") or "unreadable"
        return SuspectReport(
            suspect,
            Verdict.INCONCLUSIVE,
            f"{b:,} queued, but garage.toml not read ({reason}): the updater may be off",
            detail="; ".join(filter(None, (remedy(reason), insert))),
            remedy=f"grep disable_merkle_updater {config.config_path}",
        )
    per_minute = (b - a) / r.elapsed_seconds * 60 if r.elapsed_seconds > 0 else None
    verdict = Verdict.IMPLICATED if b > MERKLE_QUEUE_LIMIT else Verdict.CLEARED
    return SuspectReport(
        suspect,
        verdict,
        f"{a:,} -> {b:,} in {r.elapsed_seconds:.0f} s: {r.writes.merkle_state}, "
        f"{_signed(per_minute)}/min (limit {MERKLE_QUEUE_LIMIT})",
        detail=f"A draining queue is still a suspect: writes contend with it. {insert}",
    )


def _delete_load(
    config: GarageConfig,
    window: Window,
    r: Readings | None,
    log_lines: list[str] | None,
    io_pressure: SuspectReport,
) -> SuspectReport:
    """Deletes under the limit are cleared; over it they are implicated only beside
    implicated IO pressure. The rate is the log's, so it reads while Garage's own
    metrics time out; Garage's counter stands in when the log is unread."""
    suspect = "delete load"
    load = None if r is None else r.deletes
    recent = None if log_lines is None else _recent_deletes(log_lines)
    if recent is not None:
        rate, evidence = recent
    elif r is not None and load is not None and load.deletes_per_minute is not None:
        rate = load.deletes_per_minute
        evidence = f"{rate:,.1f} delete requests/min over {r.elapsed_seconds:.0f} s"
    elif log_lines is None:
        return _no_log(suspect, config, window)
    else:
        return SuspectReport(
            suspect, Verdict.INCONCLUSIVE, "no timestamped lines in the log"
        )
    evidence += f" (limit {DELETES_PER_MINUTE_LIMIT:g}/min)"
    cost = _delete_cost(r, load)
    if rate < DELETES_PER_MINUTE_LIMIT:
        return SuspectReport(suspect, Verdict.CLEARED, evidence, detail=cost)
    if io_pressure.verdict is Verdict.IMPLICATED:
        return SuspectReport(
            suspect,
            Verdict.IMPLICATED,
            evidence,
            detail=f"Running beside implicated IO pressure. {cost}".strip(),
        )
    if io_pressure.verdict is Verdict.INCONCLUSIVE:
        return SuspectReport(
            suspect,
            Verdict.INCONCLUSIVE,
            evidence,
            detail=f"Cannot tell whether it hurts: IO pressure is inconclusive. {cost}".strip(),
            remedy=io_pressure.remedy,
        )
    return SuspectReport(
        suspect,
        Verdict.CLEARED,
        evidence,
        detail=f"IO pressure is not implicated. {cost}".strip(),
    )


def _recent_deletes(log_lines: list[str]) -> tuple[float, str] | None:
    """Delete requests a minute over the log's last ``RECENT_MINUTES`` (less
    when the log is shorter, never under one minute), and the evidence line; None
    when no line carries a timestamp. Counts lines only: no path is kept."""
    stamps = [s for s in (_when(line) for line in log_lines) if s is not None]
    if not stamps:
        return None
    end = stamps[-1]
    minutes = min(
        float(RECENT_MINUTES), max(1.0, (end - stamps[0]).total_seconds() / 60)
    )
    start = end - timedelta(minutes=minutes)
    total = recent = 0
    for line in log_lines:
        if _DELETE_LINE.search(line) is None:
            continue
        total += 1
        at = _when(line)
        if at is not None and at >= start:
            recent += 1
    rate = recent / minutes
    return rate, (
        f"{recent:,} delete requests in the {minutes:.0f} min to {end:%H:%M:%S} UTC, "
        f"{rate:,.1f}/min; {total:,} in the window"
    )


def _delete_cost(r: Readings | None, load: DeleteLoad | None) -> str:
    """What the queues did over the reading gap: evidence, never judged."""
    if r is None or load is None or load.gc_per_minute is None:
        return ""
    a, b = r.before.garage.stats, r.after.garage.stats
    if a is None or b is None:
        return ""
    line = (
        f"GC todo {a.gc_queue:,} -> {b.gc_queue:,} ({_signed(load.gc_per_minute)}/min), "
        f"resync {a.resync_queue:,} -> {b.resync_queue:,} in {r.elapsed_seconds:.0f} s"
    )
    per = load.gc_per_delete
    if per is not None:
        line += f"; GC todo grew {per:,.1f} per delete request"
    return line + " (shown, not judged)."


def _resync_errors(r: Readings | None) -> SuspectReport:
    suspect = "resync errors"
    if r is None:
        return _past(suspect)
    stats = r.after.garage.stats
    if stats is None:
        return _missing_garage(suspect, r, "node_stats")
    verdict = Verdict.IMPLICATED if stats.resync_errors > 0 else Verdict.CLEARED
    return SuspectReport(
        suspect,
        verdict,
        f"{stats.resync_errors:,} block(s) with resync errors",
        detail=f"resync length {stats.resync_queue:,} and GC todo {stats.gc_queue:,} "
        "count scheduled work, not backlog: shown, not judged.",
    )


def _maintenance(
    config: GarageConfig,
    window: Window,
    log_lines: list[str] | None,
    partners: list[SuspectReport],
) -> SuspectReport:
    """Maintenance alone is cleared; it is implicated only beside IO pressure or the
    Merkle queue, and unknown while either of those is unknown. Lines older than the
    log's last ``RECENT_MINUTES`` are not beside anything read now."""
    suspect = "maintenance load"
    if log_lines is None:
        return _no_log(suspect, config, window)
    kinds: dict[str, int] = {}
    first = last = ""
    last_at = end = None
    for line in log_lines:
        end = _when(line) or end
        kind = next((k for marker, k in _MAINTENANCE if marker in line), None)
        if kind is not None:
            kinds[kind] = kinds.get(kind, 0) + 1
            last, last_at = _stamp(line), _when(line)
            first = first or last
    if not kinds:
        return SuspectReport(suspect, Verdict.CLEARED, "no maintenance lines in window")
    seen = ", ".join(f"{k} {n}" for k, n in sorted(kinds.items()))
    evidence = f"{seen}; first at {first}"
    if last != first:
        evidence += f", last at {last}"
    if last_at and end and end - last_at > timedelta(minutes=RECENT_MINUTES):
        ago = f"The last line is {(end - last_at).total_seconds() / 60:,.0f} min before the log's end"
        if set(kinds) == {"snapshot"}:
            return SuspectReport(
                suspect,
                Verdict.CLEARED,
                evidence,
                detail=f"{ago}: not beside what is read now.",
            )
        return SuspectReport(
            suspect,
            Verdict.INCONCLUSIVE,
            evidence,
            detail=f"{ago}; a scrub, repair, rebalance or sync that started "
            "then may still be running.",
            remedy=f"{config.docker_binary} exec {config.container_name} "
            f"{config.garage_binary} worker list",
        )
    implicated = [p.suspect for p in partners if p.verdict is Verdict.IMPLICATED]
    if implicated:
        return SuspectReport(
            suspect,
            Verdict.IMPLICATED,
            evidence,
            detail=f"Running beside implicated {' and '.join(implicated)}.",
        )
    unknown = [p for p in partners if p.verdict is Verdict.INCONCLUSIVE]
    if unknown:
        return SuspectReport(
            suspect,
            Verdict.INCONCLUSIVE,
            evidence,
            detail=f"Cannot tell whether it hurts: {unknown[0].suspect} is inconclusive.",
            remedy=unknown[0].remedy,
        )
    return SuspectReport(
        suspect,
        Verdict.CLEARED,
        evidence,
        detail="Neither IO pressure nor the Merkle queue is implicated.",
    )


def _shutdowns(
    config: GarageConfig, window: Window, log_lines: list[str] | None
) -> SuspectReport:
    suspect = "garage shutdowns"
    if log_lines is None:
        return _no_log(suspect, config, window)
    ends: list[str] = []
    drained_since_end = False
    for line in log_lines:
        end = next((how for marker, how in _SHUTDOWN_ENDS if marker in line), None)
        if end is not None:
            ends.append(f"{_stamp(line)} {end}")
            drained_since_end = False
        elif _DRAINED in line:
            drained_since_end = True
    if drained_since_end:
        ends.append("workers drained with no closing line (killed mid-shutdown?)")
    if ends:
        return SuspectReport(suspect, Verdict.IMPLICATED, "; ".join(ends))
    return SuspectReport(
        suspect,
        Verdict.INCONCLUSIVE,
        "no graceful shutdown seen",
        detail="A kill or a crash leaves no shutdown line; the container's start "
        "time and restart count tell.",
        remedy=f"docker inspect --format '{{{{.State.StartedAt}}}} restarts={{{{.RestartCount}}}}' "
        f"{config.container_name}",
    )


# ---- shared pieces ----


def _past(suspect: str) -> SuspectReport:
    return SuspectReport(
        suspect,
        Verdict.INCONCLUSIVE,
        _LIVE_ONLY,
        detail="A reading is taken now, never for a past window.",
        remedy="stormpulse garage investigate health",
    )


def _missing_garage(suspect: str, r: Readings, part: writes.Part) -> SuspectReport:
    reason = r.after.garage.reason(part) or r.before.garage.reason(part) or "unreadable"
    return SuspectReport(
        suspect,
        Verdict.INCONCLUSIVE,
        f"Garage {part} not read: {reason}",
        detail=remedy(reason),
        remedy="stormpulse garage init"
        if reason == "not_configured"
        else "stormpulse garage writes",
    )


def _no_log(suspect: str, config: GarageConfig, window: Window) -> SuspectReport:
    return SuspectReport(
        suspect,
        Verdict.INCONCLUSIVE,
        f"container log not read for {config.container_name!r}",
        remedy=" ".join(_log_argv(config, window)),
    )


def _disks(r: Readings) -> str:
    """The storage evidence line: device or pool, latency, busy, throughput."""
    w = r.writes
    parts = []
    for role, label, s in (("data", "data", w.data), ("metadata", "meta", w.metadata)):
        if s is None:
            reason = r.after.host.reason(role) or r.before.host.reason(role)
            parts.append(f"{label}: - ({reason or 'no rates'})")
            continue
        mbs = s.bytes_written_per_second
        line = f"{label}: {'device' if s.kind == 'device' else 'pool'} {s.name}, "
        line += f"write {_ms(s.write_mean_ms)}"
        if s.write_high_ms is not None:
            line += f" p95 {_ms(s.write_high_ms)}"
        if s.busy_percent is not None:
            line += f", {s.busy_percent:.0f}% busy"
        line += f", {_num(None if mbs is None else mbs / 1e6)} MB/s"
        m = s.worst_member
        if m is not None:
            busy = "-" if m.busy_percent is None else f"{m.busy_percent:.0f}%"
            line += f", worst member {m.name} {_ms(m.write_mean_ms)} {busy} busy"
        parts.append(line)
    return "; ".join(parts)


def _ms(v: float | None) -> str:
    return "-" if v is None else f"{v:.1f} ms"


def _num(v: float | None) -> str:
    return "-" if v is None else f"{v:,.1f}"


def _signed(v: float | None) -> str:
    return "-" if v is None else f"{v:+,.0f}"


def _when(line: str) -> datetime | None:
    """The docker timestamp a line opens with, to the second; None when it has none."""
    try:
        return datetime.strptime(line[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def _stamp(line: str) -> str:
    """The docker timestamp a ``--timestamps`` line opens with, to the second (UTC)."""
    return line[:19].replace("T", " ")


def _log_argv(config: GarageConfig, window: Window) -> list[str]:
    # Naive local times, which docker reads as the client's local time.
    argv = [config.docker_binary, "logs", "--timestamps"]
    for flag, at in (("--since", window.since), ("--until", window.until)):
        if at is not None:
            argv += [flag, at.strftime("%Y-%m-%dT%H:%M:%S")]
    return [*argv, config.container_name]


def _read_log(config: GarageConfig, window: Window) -> list[str] | None:
    """The container's log for the window, timestamped; None on any failure."""
    argv = _log_argv(config, window)
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=_LOG_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    # Garage logs to stderr (src/garage/main.rs:283), which docker passes through.
    return (done.stdout + done.stderr).splitlines()
