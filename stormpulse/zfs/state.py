"""The state blob (CORE-013 d5): every pool, its vdev tree, logs and spares, as
read from ``zpool status -j --json-int``. Guids stay out: they exceed 2^63."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from stormpulse.integrations import Freshness

# The key a pool, a vdev and a scan each name their own state with.
_STATE = "state"


class ZfsStatusUnparseable(ValueError):
    """``zpool status`` output this reader cannot type: not JSON, a key missing or mistyped."""


@dataclass(frozen=True, slots=True)
class ZfsScan:
    """The pool's last or running scrub or resilver, as ``scan_stats`` reports it."""

    function: str
    state: str
    start_epoch_seconds: int
    end_epoch_seconds: int  # 0 while the scan runs
    to_examine_bytes: int
    examined_bytes: int
    errors: int


@dataclass(frozen=True, slots=True)
class ZfsVdev:
    """One vdev and its children, named as ZFS prints it. Counts are None where
    ZFS keeps none, as on an idle spare."""

    name: str
    vdev_type: str
    state: str
    read_errors: int | None
    write_errors: int | None
    checksum_errors: int | None
    children: tuple[ZfsVdev, ...] = ()


@dataclass(frozen=True, slots=True)
class ZfsPool:
    """One pool: data vdevs below the root, then logs and spares, which ZFS lists beside them."""

    name: str
    state: str
    error_count: int
    scan: ZfsScan | None
    vdevs: tuple[ZfsVdev, ...]
    logs: tuple[ZfsVdev, ...] = ()
    spares: tuple[ZfsVdev, ...] = ()


@dataclass(frozen=True, slots=True)
class ZfsState:
    """Every pool on the host, in the order zpool prints them."""

    pools: tuple[ZfsPool, ...]
    # Off the blob: the push envelope carries when this was read (CORE-011 d5).
    read: Freshness = field(default=Freshness(), metadata={"wire": False})

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("read")
        return d

    def freshness(self) -> Freshness:
        return self.read

    def summary(self) -> str:
        return f"{len(self.pools)} pools"


def _get(
    doc: Mapping[str, Any], key: str, kind: type, *, optional: bool = False
) -> Any:
    value = doc.get(key)
    if value is None and optional:
        return value
    # bool is an int; a count that reads true is not a count.
    if not isinstance(value, kind) or isinstance(value, bool):
        raise ZfsStatusUnparseable(f"{key!r}: expected {kind.__name__}")
    return value


def _each_vdev(group: Mapping[str, Any]) -> tuple[ZfsVdev, ...]:
    return tuple(_vdev(_get(group, key, dict)) for key in group)


def _vdev(doc: Mapping[str, Any]) -> ZfsVdev:
    return ZfsVdev(
        name=_get(doc, "name", str),
        vdev_type=_get(doc, "vdev_type", str),
        state=_get(doc, _STATE, str),
        read_errors=_get(doc, "read_errors", int, optional=True),
        write_errors=_get(doc, "write_errors", int, optional=True),
        checksum_errors=_get(doc, "checksum_errors", int, optional=True),
        children=_each_vdev(_get(doc, "vdevs", dict, optional=True) or {}),
    )


def _scan(doc: Mapping[str, Any]) -> ZfsScan | None:
    scan = _get(doc, "scan_stats", dict, optional=True)
    if scan is None:
        return None
    return ZfsScan(
        function=_get(scan, "function", str),
        state=_get(scan, _STATE, str),
        start_epoch_seconds=_get(scan, "start_time", int),
        end_epoch_seconds=_get(scan, "end_time", int),
        to_examine_bytes=_get(scan, "to_examine", int),
        examined_bytes=_get(scan, "examined", int),
        errors=_get(scan, "errors", int),
    )


def _pool(doc: Mapping[str, Any]) -> ZfsPool:
    roots = _each_vdev(_get(doc, "vdevs", dict))
    if len(roots) != 1:
        raise ZfsStatusUnparseable(f"expected one root vdev, got {len(roots)}")
    return ZfsPool(
        name=_get(doc, "name", str),
        state=_get(doc, _STATE, str),
        error_count=_get(doc, "error_count", int),
        scan=_scan(doc),
        vdevs=roots[0].children,
        logs=_each_vdev(_get(doc, "logs", dict, optional=True) or {}),
        spares=_each_vdev(_get(doc, "spares", dict, optional=True) or {}),
    )


def parse_status(stdout: str, read: Freshness = Freshness()) -> ZfsState:
    """Type one ``zpool status -j --json-int`` document; raises ``ZfsStatusUnparseable``."""
    try:
        doc = json.loads(stdout)
    except ValueError as exc:
        raise ZfsStatusUnparseable("not JSON") from exc
    if not isinstance(doc, dict):
        raise ZfsStatusUnparseable("not a JSON object")
    pools = _get(doc, "pools", dict)
    return ZfsState(pools=tuple(_pool(_get(pools, k, dict)) for k in pools), read=read)
