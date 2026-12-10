"""Tests for LogShipper."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from stormpulse.config import LogGroupConfig
from stormpulse.logging.docker_tailer import DockerTailer
from stormpulse.logging.outcome import Empty
from stormpulse.logging.positions import LogPositionStore
from stormpulse.logging.receipt import FileGeneration, Receipt
from stormpulse.logging.shipper import Batch, LogShipper
from stormpulse.logging.tailer import LogTailer


def _make_group(
    source_path: Path,
    *,
    parser: str = "stormpulse",
    filter_contains: str = "",
    max_batch: int = 50,
) -> LogGroupConfig:
    return LogGroupConfig(
        name="test",
        enabled=True,
        source_type="file",
        source_path=source_path,
        filter_contains=filter_contains,
        parser=parser,
        ship_interval_seconds=10.0,
        max_lines_per_batch=max_batch,
    )


def _stormpulse_line(message: str) -> str:
    return json.dumps(
        {
            "ts": "2026-04-10T13:00:00Z",
            "level": "INFO",
            "message": message,
            "event_type": "connection",
        }
    )


def test_empty_source_says_empty(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "t.log"
    log.touch()
    group = _make_group(log)
    shipper = LogShipper(group, LogTailer(group, store))
    assert shipper.collect_batch() == Empty(at=0)
    store.close()


def test_parses_valid_lines(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "t.log"
    log.write_text(_stormpulse_line("a") + "\n" + _stormpulse_line("b") + "\n")
    group = _make_group(log)
    shipper = LogShipper(group, LogTailer(group, store))
    batch = shipper.collect_batch()
    assert isinstance(batch, Batch)
    assert len(batch.lines) == 2
    assert batch.dropped == 0
    assert batch.from_position == 0
    assert isinstance(batch.to_position, int)
    assert batch.to_position > 0
    store.close()


def test_malformed_lines_counted_as_dropped(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "t.log"
    log.write_text(
        _stormpulse_line("ok") + "\nnot json\n" + _stormpulse_line("ok2") + "\n"
    )
    group = _make_group(log)
    shipper = LogShipper(group, LogTailer(group, store))
    batch = shipper.collect_batch()
    assert isinstance(batch, Batch)
    assert len(batch.lines) == 2
    assert batch.dropped == 1
    store.close()


def test_filter_contains_skips_non_matching(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "t.log"
    log.write_text(
        _stormpulse_line("keep this") + "\n" + _stormpulse_line("drop this") + "\n"
    )
    group = _make_group(log, filter_contains="keep")
    shipper = LogShipper(group, LogTailer(group, store))
    batch = shipper.collect_batch()
    assert isinstance(batch, Batch)
    assert len(batch.lines) == 1
    # Skipped lines are NOT counted as dropped (they're just not for us)
    assert batch.dropped == 0
    store.close()


def test_max_batch_limit_respected(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "t.log"
    log.write_text("".join(_stormpulse_line(f"m{i}") + "\n" for i in range(10)))
    group = _make_group(log, max_batch=3)
    shipper = LogShipper(group, LogTailer(group, store))
    batch = shipper.collect_batch()
    assert isinstance(batch, Batch)
    assert len(batch.lines) == 3
    # Remaining lines should be available on next call after confirm
    assert isinstance(batch.to_position, int)
    assert shipper.confirm(batch.receipt)
    batch2 = shipper.collect_batch()
    assert isinstance(batch2, Batch)
    assert len(batch2.lines) == 3
    store.close()


def test_unknown_parser_raises(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "t.log"
    group = LogGroupConfig(
        name="x",
        enabled=True,
        source_type="file",
        source_path=log,
        filter_contains="",
        parser="not_a_parser",
        ship_interval_seconds=10.0,
        max_lines_per_batch=5,
    )
    with pytest.raises(ValueError):
        LogShipper(group, LogTailer(group, store))
    store.close()


def test_position_not_advanced_without_confirm(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "t.log"
    log.write_text(_stormpulse_line("a") + "\n")
    group = _make_group(log)
    shipper = LogShipper(group, LogTailer(group, store))
    batch1 = shipper.collect_batch()
    assert isinstance(batch1, Batch)
    # Without confirm, position in store is still 0
    assert store.get("test") == (0, None)
    # Re-reading returns the same lines again
    batch2 = shipper.collect_batch()
    assert isinstance(batch2, Batch)
    assert len(batch2.lines) == len(batch1.lines)
    store.close()


def test_all_filtered_says_empty(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "t.log"
    log.write_text(_stormpulse_line("irrelevant") + "\n")
    group = _make_group(log, filter_contains="needle")
    shipper = LogShipper(group, LogTailer(group, store))
    assert shipper.collect_batch() == Empty(at=log.stat().st_size)
    store.close()


def test_all_dropped_ships_drop_count(tmp_path: Path) -> None:
    """Unparseable source still ships dropped count so dashboard sees the signal."""
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "t.log"
    log.write_text("bad\nbad\nbad\n")
    group = _make_group(log)
    shipper = LogShipper(group, LogTailer(group, store))
    batch = shipper.collect_batch()
    assert isinstance(batch, Batch)
    assert batch.lines == []
    assert batch.dropped == 3
    store.close()


def test_shipper_with_docker_tailer(tmp_path: Path) -> None:
    """Confirm LogShipper works when handed a DockerTailer - to_position
    is a string timestamp (not int) and confirm_shipped accepts it."""
    store = LogPositionStore(tmp_path / "pos.db")
    group = LogGroupConfig(
        name="web",
        enabled=True,
        source_type="docker",
        source_path=Path(""),
        filter_contains="",
        parser="docker_raw",
        ship_interval_seconds=10.0,
        max_lines_per_batch=50,
        container_name="web",
        docker_binary="/usr/bin/docker",
    )
    store.set_docker_ts("web", "web", "2026-04-16T13:00:00.000000Z")
    tailer = DockerTailer(group, store)
    shipper = LogShipper(group, tailer)

    stdout = "2026-04-16T13:00:01.000000Z some log line\n"
    with patch("stormpulse.logging.docker_tailer.subprocess.run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=stdout,
            stderr="",
        )
        batch = shipper.collect_batch()

    assert isinstance(batch, Batch)
    assert len(batch.lines) == 1
    assert isinstance(batch.to_position, str)
    assert batch.to_position > "2026-04-16T13:00:01.000000Z"
    # Confirm round-trips through the store cleanly
    assert shipper.confirm(batch.receipt)
    assert store.get_docker_ts("web") == batch.to_position
    store.close()


# ---------------------------------------------------------------------------
# bucket_id stamping
# ---------------------------------------------------------------------------

from stormpulse.garage.bucket_resolver import BucketIdResolver  # noqa: E402
from stormpulse.garage.state import (  # noqa: E402
    GarageBucket,
    GarageKeyRef,
    GarageState,
)

_GARAGE_LINE = (
    "2026-04-10T13:23:51.766230Z  INFO garage_api_common::generic_server: "
    "192.0.2.10 (via [::1]:37780) (key {key}) HEAD /{bucket}\n"
)


def _garage_group(source_path: Path) -> LogGroupConfig:
    return _make_group(source_path, parser="garage_s3")


_GARAGE = "2026-10-27T19:16:00.000000Z  INFO garage_api_common::generic_server: "
_SCANNER_LINE = _GARAGE + "203.0.113.9 (via [::1]:1234) GET /"
_ADMIN_POLL_LINE = (
    "2026-10-27T19:16:00.000000Z  INFO garage_api_admin::api_server: "
    "Proxied admin API request: GetKeyInfo"
)


def _collect_garage(tmp_path: Path, lines: list[str]) -> Batch:
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "garage.log"
    log.write_text("".join(line + "\n" for line in lines))
    group = _garage_group(log)
    batch = LogShipper(group, LogTailer(group, store)).collect_batch()
    store.close()
    assert isinstance(batch, Batch)
    return batch


def test_scanner_lines_ship_as_declined_not_dropped(tmp_path: Path) -> None:
    """A quiet node's only lines, anonymous scanner requests: declined=20 dropped=0."""
    batch = _collect_garage(tmp_path, [_SCANNER_LINE] * 20)
    assert (batch.lines, batch.declined, batch.dropped) == ([], 20, 0)


def test_declined_and_unreadable_lines_are_counted_apart(tmp_path: Path) -> None:
    lines = [_SCANNER_LINE, _ADMIN_POLL_LINE, "a format Garage never wrote"]
    batch = _collect_garage(tmp_path, lines)
    assert (batch.lines, batch.declined, batch.dropped) == ([], 2, 1)


def _resolver_for(key_id: str, bucket_name: str, bucket_id: str) -> BucketIdResolver:
    state = GarageState(
        node_id="n1",
        hostname="h",
        zone="z",
        capacity_gb=1.0,
        data_avail_gb=1.0,
        version="v",
        healthy=True,
        object_count=0,
        keys=[],
        peers=[],
        buckets=[
            GarageBucket(
                id=bucket_id,
                alias="",
                size_bytes=0,
                object_count=0,
                keys=[
                    GarageKeyRef(
                        key_id=key_id,
                        key_name="k",
                        permissions="RWO",
                        bucket_local_aliases=(bucket_name,),
                    )
                ],
                website_access=False,
                website_index_document="index.html",
                website_error_document=None,
                quota_max_size_bytes=None,
                quota_max_objects=None,
            ),
        ],
    )
    return BucketIdResolver.from_state(state)


def test_garage_s3_line_stamped_with_resolved_bucket_id(tmp_path: Path) -> None:
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "garage.log"
    log.write_text(_GARAGE_LINE.format(key="GKaccount01", bucket="media"))
    group = _garage_group(log)
    shipper = LogShipper(group, LogTailer(group, store))
    resolver = _resolver_for("GKaccount01", "media", "bid-media-000001")

    batch = shipper.collect_batch(resolver)
    assert isinstance(batch, Batch)
    assert len(batch.lines) == 1
    assert batch.lines[0]["bucket_id"] == "bid-media-000001"
    store.close()


def test_garage_s3_line_unresolved_gets_empty_bucket_id(tmp_path: Path) -> None:
    # Brand-new bucket not in the last state snapshot -> '' (website falls
    # back to key-anchoring).
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "garage.log"
    log.write_text(_GARAGE_LINE.format(key="GKaccount01", bucket="brand-new"))
    group = _garage_group(log)
    shipper = LogShipper(group, LogTailer(group, store))
    resolver = _resolver_for("GKaccount01", "media", "bid-media-000001")

    batch = shipper.collect_batch(resolver)
    assert isinstance(batch, Batch)
    assert batch.lines[0]["bucket_id"] == ""
    store.close()


def test_garage_s3_no_resolver_stamps_empty_bucket_id(tmp_path: Path) -> None:
    # bucket_id is always present on a garage_s3 line (CORE-011 decision 10):
    # no resolver yet (no state read) reads the same as unresolved.
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "garage.log"
    log.write_text(_GARAGE_LINE.format(key="GKaccount01", bucket="media"))
    group = _garage_group(log)
    shipper = LogShipper(group, LogTailer(group, store))

    batch = shipper.collect_batch()
    assert isinstance(batch, Batch)
    assert batch.lines[0]["bucket_id"] == ""
    store.close()


def test_caddy_group_ignores_resolver_though_its_rows_name_a_bucket(
    tmp_path: Path,
) -> None:
    # A Caddy row names its bucket but carries no key id, so the resolver
    # cannot anchor it: stamping is gated by parser, never by a bucket field.
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "caddy.log"
    log.write_text(
        json.dumps(
            {
                "ts": "2026-04-10T13:00:00Z",
                "status": 200,
                "request": {"method": "GET", "uri": "/media/photos/x.jpg"},
            }
        )
        + "\n"
    )
    group = _make_group(log, parser="caddy_json")
    shipper = LogShipper(group, LogTailer(group, store))
    resolver = _resolver_for("GKaccount01", "media", "bid-media-000001")

    batch = shipper.collect_batch(resolver)
    assert isinstance(batch, Batch)
    assert batch.lines[0]["bucket"] == "media"
    assert "bucket_id" not in batch.lines[0]
    store.close()


def test_non_garage_group_ignores_resolver(tmp_path: Path) -> None:
    # A resolver passed to a non-garage_s3 group never stamps bucket_id.
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "t.log"
    log.write_text(_stormpulse_line("a") + "\n")
    group = _make_group(log)  # parser="stormpulse"
    shipper = LogShipper(group, LogTailer(group, store))
    resolver = _resolver_for("GKaccount01", "media", "bid-media-000001")

    batch = shipper.collect_batch(resolver)
    assert isinstance(batch, Batch)
    assert "bucket_id" not in batch.lines[0]
    store.close()


def test_confirm_reports_and_logs_a_refused_receipt(
    tmp_path: Path, store: LogPositionStore, caplog: pytest.LogCaptureFixture
) -> None:
    log = tmp_path / "t.log"
    log.write_text(_stormpulse_line("old") + "\n")
    group = _make_group(log)
    shipper = LogShipper(group, LogTailer(group, store))
    batch = shipper.collect_batch()
    assert isinstance(batch, Batch)
    log.rename(tmp_path / "t.log.1")
    log.write_text(_stormpulse_line("new") + "\n")

    with caplog.at_level("INFO", logger="stormpulse.logging.shipper"):
        assert not shipper.confirm(batch.receipt)

    assert "Refused log receipt for group test" in caplog.text
    assert store.get("test") == (0, None)


def _filtered_then_needle(
    tmp_path: Path, store: LogPositionStore
) -> tuple[LogShipper, int]:
    """Two filtered lines then a match, read two at a time; returns the filtered end."""
    log = tmp_path / "t.log"
    first = _stormpulse_line("skip1") + "\n" + _stormpulse_line("skip2") + "\n"
    log.write_text(first + _stormpulse_line("needle") + "\n")
    group = _make_group(log, filter_contains="needle", max_batch=2)
    return LogShipper(group, LogTailer(group, store)), len(first)


def test_a_wholly_filtered_read_consumes_its_range_when_nothing_is_pending(
    tmp_path: Path, store: LogPositionStore
) -> None:
    shipper, filtered_end = _filtered_then_needle(tmp_path, store)
    assert shipper.collect_batch(pending=()) == Empty(more=True, at=filtered_end)
    assert store.get("test")[0] == filtered_end
    batch = shipper.collect_batch(pending=())
    assert isinstance(batch, Batch)
    assert [e["message"] for e in batch.lines] == ["needle"]


def test_a_wholly_filtered_read_checkpoints_nothing_when_pending_is_unknown(
    tmp_path: Path, store: LogPositionStore
) -> None:
    shipper, filtered_end = _filtered_then_needle(tmp_path, store)
    assert shipper.collect_batch() == Empty(at=filtered_end)
    assert store.get("test") == (0, None)


def test_a_pending_receipt_below_the_filtered_end_holds_the_checkpoint(
    tmp_path: Path, store: LogPositionStore
) -> None:
    shipper, filtered_end = _filtered_then_needle(tmp_path, store)
    inode = (tmp_path / "t.log").stat().st_ino
    in_flight = Receipt(
        "test", str(tmp_path / "t.log"), FileGeneration(inode, 0, b""), 0, 9
    )
    assert shipper.collect_batch(pending=(in_flight,)) == Empty(at=filtered_end)
    assert store.get("test") == (0, None)


def test_a_batch_says_whether_its_read_filled_the_cap(tmp_path: Path) -> None:
    """``more`` is what lets the loop read again on the ACK instead of the interval."""
    log = tmp_path / "t.log"
    log.write_text("".join(_stormpulse_line(m) + "\n" for m in "abc"))
    store = LogPositionStore(tmp_path / "pos.db")
    group = _make_group(log, max_batch=2)
    shipper = LogShipper(group, LogTailer(group, store))

    full = shipper.collect_batch()
    assert isinstance(full, Batch) and full.more
    assert shipper.confirm(full.receipt)
    rest = shipper.collect_batch()
    assert isinstance(rest, Batch) and not rest.more
    store.close()


# ---------------------------------------------------------------------------
# exclude_pattern: a line shape the group leaves on the node
# ---------------------------------------------------------------------------

_QUIET = r"<< status=[23]\d\d req_chunks="


def _journal_line(message: str) -> str:
    return json.dumps(
        {
            "__REALTIME_TIMESTAMP": "1765370000000000",
            "MESSAGE": message,
            "_SYSTEMD_UNIT": "some-proxy.service",
        }
    )


def _collect_excluding(tmp_path: Path, messages: list[str], pattern: str) -> Batch:
    store = LogPositionStore(tmp_path / "pos.db")
    log = tmp_path / "journal.log"
    log.write_text("".join(_journal_line(m) + "\n" for m in messages))
    group = LogGroupConfig(
        name="test",
        enabled=True,
        source_type="file",
        source_path=log,
        filter_contains="",
        parser="journald",
        ship_interval_seconds=10.0,
        max_lines_per_batch=50,
        exclude_pattern=pattern,
    )
    batch = LogShipper(group, LogTailer(group, store)).collect_batch()
    store.close()
    assert isinstance(batch, Batch)
    return batch


def test_an_excluded_line_shape_stays_on_the_node_and_is_counted(
    tmp_path: Path,
) -> None:
    """Successes are left behind; a failure, an error and other lines ship."""
    kept = [
        "enforce << status=503 req_chunks=0 req_bytes=0",
        'enforce << status=200 err="upstream reset" req_chunks=1 req_bytes=9',
        "enforce << status=0 req_chunks=0 req_bytes=0",
        "guard deny status=507 slug=pool_exhausted",
        "guard reload: applied policy generation 7",
    ]
    quiet = [
        "enforce << status=200 req_chunks=1 req_bytes=4096",
        "enforce << status=204 req_chunks=0 req_bytes=0",
        "shadow << status=304 req_chunks=0 req_bytes=0",
    ]
    batch = _collect_excluding(tmp_path, [quiet[0], *kept, *quiet[1:]], _QUIET)
    assert [entry["message"] for entry in batch.lines] == kept
    assert (batch.declined, batch.dropped) == (3, 0)


def test_a_read_of_only_excluded_lines_still_moves_its_position(
    tmp_path: Path,
) -> None:
    """Nothing ships, the count does, and the receipt covers the whole read."""
    messages = ["enforce << status=200 req_chunks=1 req_bytes=1"] * 5
    batch = _collect_excluding(tmp_path, messages, _QUIET)
    assert (batch.lines, batch.declined, batch.dropped) == ([], 5, 0)
    assert batch.to_position != batch.from_position


def test_no_exclude_pattern_ships_every_line(tmp_path: Path) -> None:
    messages = ["enforce << status=200 req_chunks=1 req_bytes=1"] * 3
    batch = _collect_excluding(tmp_path, messages, "")
    assert (len(batch.lines), batch.declined) == (3, 0)
