"""Latency histograms as (upper bound, count in that bucket) pairs, ascending.

Garage's ``/metrics`` (cumulative, converted at its parse edge) and ``zpool iostat -w``
(per bucket already) both reduce to this; a rate reads the ``gap`` between two readings.
"""

from __future__ import annotations

# The high percentile every histogram is read at.
HIGH_PERCENTILE = 0.95

Buckets = tuple[tuple[float, int], ...]


def per_bucket(cumulative: Buckets) -> Buckets:
    """Prometheus ``le`` counts (each includes the ones below) as counts per bucket."""
    out: list[tuple[float, int]] = []
    below = 0
    for le, count in cumulative:
        out.append((le, count - below))
        below = count
    return tuple(out)


def gap(a: Buckets, b: Buckets) -> Buckets | None:
    """Per-bucket counts added from *a* to *b*; None when one went back (a restart)."""
    before = dict(a)
    added = tuple((le, n - before.get(le, 0)) for le, n in b)
    return None if any(n < 0 for _, n in added) else added


def quantile(
    buckets: Buckets | None, total: int | None = None, q: float = HIGH_PERCENTILE
) -> float | None:
    """The upper bound of the bucket holding fraction *q* of *total* (default: every
    count in *buckets*); None when nothing was counted or it lies past the last bound."""
    if buckets is None:
        return None
    total = sum(n for _, n in buckets) if total is None else total
    if total <= 0:
        return None
    seen = 0
    for le, n in buckets:
        seen += n
        if seen >= q * total:
            return le
    return None
