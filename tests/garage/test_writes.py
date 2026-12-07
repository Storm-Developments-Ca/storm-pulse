"""The writes reading's Garage half: parsers over Garage's own shapes, rates between
two readings, and a reading that keeps every part it could get."""

from __future__ import annotations

import dataclasses
import http.client
import json
from pathlib import Path

import pytest

from stormpulse.garage import admin_api, writes
from stormpulse.garage.config import GarageConfig
from stormpulse.garage.writes import Counters, Histogram, WritesReading
from stormpulse.garage.writes_blocks import GarageNodeStats, GarageWritesFailure
from stormpulse.garage.writes_look import remedy

# serde camelCase of LocalGetNodeStatisticsResponse in a node=self MultiResponse
# (garage src/api/admin/api.rs:1281-1323, :140-148).
_NODE_STATS = {
    "success": {
        "6a8e08af2aab1083": {
            "freeform": "Garage version: v2.3.0 ...",
            "tableStats": [
                {
                    "tableName": "object",
                    "items": 7032,
                    "merkleItems": 9100,
                    "merkleQueueLen": 26000,
                    "insertQueueLen": 3,
                    "gcQueueLen": 40,
                },
                {
                    "tableName": "version",
                    "items": 6900,
                    "merkleItems": 8800,
                    "merkleQueueLen": 50,
                    "insertQueueLen": 0,
                    "gcQueueLen": 2,
                },
                {
                    "tableName": "block_ref",
                    "items": 21000,
                    "merkleItems": 27000,
                    "merkleQueueLen": 6,
                    "insertQueueLen": 1,
                    "gcQueueLen": 900,
                },
            ],
            "blockManagerStats": {
                "rcEntries": 20000,
                "resyncQueueLen": 1200,
                "resyncErrors": 3,
            },
        }
    },
    "error": {},
}

# LocalListWorkersResponse asked with busyOnly (api.rs:1377-1418): a unit variant
# serializes as a string, Throttled as an object.
_BUSY_WORKERS = {
    "success": {
        "6a8e08af2aab1083": [
            {
                "id": 3,
                "name": "object Merkle",
                "state": "busy",
                "errors": 0,
                "consecutiveErrors": 0,
                "lastError": None,
                "tranquility": None,
                "progress": None,
                "queueLength": 26000,
                "persistentErrors": None,
                "freeform": [],
            },
            {
                "id": 9,
                "name": "Block resync worker #1",
                "state": {"throttled": {"durationSecs": 0.5}},
                "errors": 2,
                "consecutiveErrors": 0,
                "lastError": {"message": "x", "secsAgo": 40},
                "tranquility": 2,
                "progress": None,
                "queueLength": 1200,
                "persistentErrors": 3,
                "freeform": [],
            },
        ]
    },
    "error": {},
}

_METRICS = """\
# HELP api_s3_request_duration Duration of API calls to the various S3 API endpoints
# TYPE api_s3_request_duration histogram
api_s3_request_duration_bucket{api_endpoint="PutObject",le="0.01"} 10
api_s3_request_duration_bucket{api_endpoint="PutObject",le="0.1"} 90
api_s3_request_duration_bucket{api_endpoint="PutObject",le="+Inf"} 100
api_s3_request_duration_sum{api_endpoint="PutObject"} 4.5
api_s3_request_duration_count{api_endpoint="PutObject"} 100
api_s3_request_duration_bucket{api_endpoint="UploadPart",le="0.01"} 0
api_s3_request_duration_bucket{api_endpoint="UploadPart",le="0.1"} 18
api_s3_request_duration_bucket{api_endpoint="UploadPart",le="+Inf"} 20
api_s3_request_duration_sum{api_endpoint="UploadPart"} 1.5
api_s3_request_duration_count{api_endpoint="UploadPart"} 20
api_s3_request_duration_bucket{api_endpoint="GetObject",le="0.01"} 500
api_s3_request_duration_bucket{api_endpoint="GetObject",le="0.1"} 500
api_s3_request_duration_bucket{api_endpoint="GetObject",le="+Inf"} 500
api_s3_request_duration_sum{api_endpoint="GetObject"} 1.0
api_s3_request_duration_count{api_endpoint="GetObject"} 500
# TYPE api_s3_error_counter counter
api_s3_error_counter{api_endpoint="PutObject",status_code="503"} 4
api_s3_error_counter{api_endpoint="GetObject",status_code="404"} 70
# TYPE block_bytes_written counter
block_bytes_written 3386618077
# TYPE block_write_duration histogram
block_write_duration_bucket{le="0.01"} 3000
block_write_duration_bucket{le="+Inf"} 3571
block_write_duration_sum 195.59
block_write_duration_count 3571
# TYPE table_put_request_duration histogram
table_put_request_duration_bucket{table_name="block_ref",le="0.5"} 677
table_put_request_duration_bucket{table_name="block_ref",le="+Inf"} 677
table_put_request_duration_sum{table_name="block_ref"} 61.6
table_put_request_duration_count{table_name="block_ref"} 677
table_put_request_duration_bucket{table_name="object",le="0.5"} 300
table_put_request_duration_bucket{table_name="object",le="+Inf"} 323
table_put_request_duration_sum{table_name="object"} 40.4
table_put_request_duration_count{table_name="object"} 323
table_put_request_counter{table_name="object"} 323
"""


class TestParsers:
    def test_node_statistics_sums_every_table(self) -> None:
        assert writes.parse_node_statistics(_NODE_STATS) == GarageNodeStats(
            items=34932,
            merkle_queue=26056,
            insert_queue=4,
            gc_queue=942,
            resync_queue=1200,
            resync_errors=3,
        )

    def test_node_statistics_before_v2_3_is_unsupported(self) -> None:
        old = {"success": {"n": {"freeform": "..."}}, "error": {}}
        assert writes.parse_node_statistics(old) == "unsupported"

    def test_node_that_failed_is_node_error(self) -> None:
        failed = {"success": {}, "error": {"n": "timeout"}}
        assert writes.parse_node_statistics(failed) == "node_error"

    def test_busy_workers_counts_and_names_busy_and_throttled(self) -> None:
        # Mutation: the name read from "progress", not WorkerInfoResp.name: no names.
        assert writes.parse_busy_workers(_BUSY_WORKERS) == (
            2,
            ("object Merkle", "Block resync worker #1"),
        )

    def test_busy_worker_names_stop_at_8_lowest_ids_first_and_the_count_is_whole(
        self,
    ) -> None:
        # Garage lists a hash map, so any order. Mutation: no cap: 12 names.
        # Mutation: no sort by id: the 8 kept are the highest ids, as listed.
        workers = [
            {"id": i, "name": f"Block resync worker #{i}", "state": "busy"}
            for i in range(12, 0, -1)
        ]
        got = writes.parse_busy_workers({"success": {"n": workers}, "error": {}})
        assert got == (12, tuple(f"Block resync worker #{i}" for i in range(1, 9)))

    @pytest.mark.parametrize(
        ("count", "names", "note"),
        [
            # Mutation: the "and N more" tail dropped: 12 busy read as two.
            (12, ("a GC", "b sync"), "busy workers: a GC, b sync and 10 more"),
            (1, ("object Merkle",), "busy workers: object Merkle"),
            # Mutation: 0 busy treated as unread: None, and a stale note stays.
            (0, (), "busy workers: none"),
            (None, (), None),
        ],
    )
    def test_the_busy_workers_note_names_them_and_counts_the_rest(
        self, count: int | None, names: tuple[str, ...], note: str | None
    ) -> None:
        r = WritesReading("t", None, count, None, None, busy_worker_names=names)
        assert r.busy_workers_note() == note

    def test_metrics_keeps_write_endpoints_only(self) -> None:
        c = writes.parse_metrics(_METRICS, monotonic=7.0)
        assert isinstance(c, Counters)
        assert c.monotonic == 7.0
        # Per bucket: cumulative 10 then 108 is 10, then 98 more.
        assert c.s3_write == Histogram(120, 6.0, ((0.01, 10), (0.1, 98)))
        assert c.s3_write_errors == 4
        assert c.bytes_written == 3386618077
        assert c.block_write == Histogram(3571, 195.59, ((0.01, 3000),))

    def test_metrics_sums_metadata_puts_over_tables(self) -> None:
        c = writes.parse_metrics(_METRICS, monotonic=0.0)
        assert isinstance(c, Counters)
        assert c.metadata_put.count == 1000
        assert c.metadata_put.sum_seconds == pytest.approx(102.0)
        assert c.metadata_put.buckets == ((0.5, 977),)

    def test_series_not_yet_recorded_reads_zero(self) -> None:
        c = writes.parse_metrics("block_bytes_written 12\n", monotonic=0.0)
        assert isinstance(c, Counters)
        assert c.s3_write == Histogram(0, 0.0, ())
        assert c.bytes_written == 12

    def test_metrics_with_no_samples_is_bad_body(self) -> None:
        assert writes.parse_metrics("<html>", monotonic=0.0) == "bad_body"


def _reading(counters: Counters | None) -> WritesReading:
    return WritesReading("t", None, None, counters, None)


def _counters(
    at: float, writes_n: int, seconds: float, *, bytes_n: int = 0
) -> Counters:
    # Every write in the 10 ms bucket: the high percentile reads 10 ms.
    h = Histogram(writes_n, seconds, ((0.01, writes_n), (0.1, 0)))
    return Counters(at, h, 0, bytes_n, h, h, 0)


class TestRates:
    def test_rate_uses_the_real_time_between_readings(self) -> None:
        # 217 more writes over 39 s: 217 / 39 * 60 = 333.8 a minute.
        before = _reading(_counters(100.0, 1000, 10.0))
        after = _reading(_counters(139.0, 1217, 12.17))
        r = writes.rates(before, after)
        assert r is not None
        assert r.elapsed_seconds == 39.0
        assert r.s3_writes_per_minute == pytest.approx(333.85, abs=0.01)
        assert r.s3_write_mean_ms == pytest.approx(10.0)
        assert r.s3_write_high_ms == pytest.approx(10.0)

    def test_no_new_writes_gives_no_latency(self) -> None:
        before = _reading(_counters(100.0, 1000, 10.0, bytes_n=5))
        after = _reading(_counters(110.0, 1000, 10.0, bytes_n=5))
        r = writes.rates(before, after)
        assert r is not None
        assert r.s3_writes_per_minute == 0.0
        assert r.bytes_written_per_second == 0.0
        assert r.s3_write_mean_ms is None
        assert r.s3_write_high_ms is None
        assert r.metadata_write_mean_ms is None

    def test_high_percentile_reads_the_gap_not_the_lifetime(self) -> None:
        # Lifetime is all fast; the 100 new writes are 90 fast, 10 slow: p95 is slow.
        a = Histogram(1000, 1.0, ((0.01, 1000), (0.1, 0)))
        b = Histogram(1100, 2.0, ((0.01, 1090), (0.1, 10)))
        before = _reading(Counters(0.0, a, 0, 0, a, a, 0))
        after = _reading(Counters(10.0, b, 0, 0, b, b, 0))
        r = writes.rates(before, after)
        assert r is not None
        assert r.s3_write_high_ms == pytest.approx(100.0)

    def test_counter_reset_gives_none_not_negative(self) -> None:
        before = _reading(_counters(0.0, 1000, 10.0, bytes_n=900))
        after = _reading(_counters(10.0, 20, 0.2, bytes_n=100))
        r = writes.rates(before, after)
        assert r is not None
        assert r.s3_writes_per_minute is None
        assert r.bytes_written_per_second is None
        assert r.s3_write_mean_ms is None

    def test_a_reading_without_counters_gives_no_rates(self) -> None:
        assert writes.rates(_reading(None), _reading(_counters(1.0, 1, 0.1))) is None


class _Garage:
    """Answers ``admin_api.fetch`` by path; a path in ``fail`` gets that failure."""

    def __init__(self, fail: dict[str, admin_api.FetchFailure] | None = None) -> None:
        self.fail = fail or {}
        self.calls: list[tuple[str, str, float, bytes | None, str]] = []

    def __call__(
        self,
        *,
        admin_url: str,
        token: str,
        method: str,
        path: str,
        timeout: float,
        body: bytes | None = None,
    ) -> tuple[str | None, admin_api.FetchFailure | None]:
        self.calls.append((method, path, timeout, body, token))
        if path in self.fail:
            return None, self.fail[path]
        answers = {
            "/v2/GetNodeStatistics?node=self": json.dumps(_NODE_STATS),
            "/v2/ListWorkers?node=self": json.dumps(_BUSY_WORKERS),
            "/metrics": _METRICS,
        }
        return answers[path], None


def _config(tmp_path: Path, toml: str, *, admin: bool = True) -> GarageConfig:
    path = tmp_path / "garage.toml"
    path.write_text(toml)
    return GarageConfig(
        enabled=True,
        container_name="garage",
        garage_binary="/garage",
        docker_binary="/usr/bin/docker",
        config_path=path,
        admin_url="http://127.0.0.1:3903" if admin else "",
        admin_token="admintok" if admin else "",
    )


def _clock(*ticks: float):
    it = iter(ticks)
    return lambda: next(it)


class TestTakeReading:
    def test_every_part_filled(self, tmp_path, monkeypatch) -> None:
        garage = _Garage()
        monkeypatch.setattr(admin_api, "fetch", garage)
        cfg = _config(tmp_path, "disable_merkle_updater = true\n")
        # metrics before, metrics after
        r = writes.take_reading(cfg, timeout=2.5, clock=_clock(10.2, 10.4))
        assert r.failed == ()
        assert r.merkle_disabled is True
        assert r.stats is not None and r.stats.merkle_queue == 26056
        assert r.busy_workers == 2
        # Mutation: take_reading drops the names it parsed: ().
        assert r.busy_worker_names == ("object Merkle", "Block resync worker #1")
        assert r.counters is not None
        assert r.counters.monotonic == pytest.approx(10.3)
        assert {c[2] for c in garage.calls} == {2.5}
        workers = next(c for c in garage.calls if "ListWorkers" in c[1])
        assert workers[0] == "POST"
        assert json.loads(workers[3] or b"") == {"busyOnly": True}

    def test_timed_out_call_leaves_only_its_part_empty(
        self, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            admin_api, "fetch", _Garage({"/v2/ListWorkers?node=self": "timeout"})
        )
        r = writes.take_reading(_config(tmp_path, ""))
        assert r.busy_workers is None
        assert r.reason("workers") == "timeout"
        assert r.failed == (GarageWritesFailure("workers", "timeout"),)
        assert r.stats is not None
        assert r.counters is not None
        assert r.merkle_disabled is False

    def test_no_admin_api_gives_none_and_the_remedy(
        self, tmp_path, monkeypatch
    ) -> None:
        garage = _Garage()
        monkeypatch.setattr(admin_api, "fetch", garage)
        r = writes.take_reading(_config(tmp_path, "", admin=False))
        assert garage.calls == []
        assert (r.stats, r.busy_workers, r.counters) == (None, None, None)
        assert r.reason("metrics") == "not_configured"
        assert "admin_url" in remedy("not_configured")
        assert r.merkle_disabled is False

    def test_unreadable_garage_toml_is_its_own_part(
        self, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setattr(admin_api, "fetch", _Garage())
        cfg = _config(tmp_path, "")
        cfg.config_path.unlink()
        r = writes.take_reading(cfg)
        assert r.merkle_disabled is None
        assert r.reason("garage_toml") == "unreadable"
        assert r.stats is not None

    def test_metrics_token_from_garage_toml(self, tmp_path, monkeypatch) -> None:
        garage = _Garage()
        monkeypatch.setattr(admin_api, "fetch", garage)
        writes.take_reading(_config(tmp_path, '[admin]\nmetrics_token = "mtok"\n'))
        tokens = {c[1]: c[4] for c in garage.calls}
        assert tokens["/metrics"] == "mtok"
        assert tokens["/v2/GetNodeStatistics?node=self"] == "admintok"


class _SilentConnection:
    """An HTTPConnection whose server never answers in time."""

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.timeout = timeout

    def request(self, *args, **kwargs) -> None:
        raise TimeoutError("timed out")


class _ForbiddenConnection(_SilentConnection):
    def request(self, *args, **kwargs) -> None:
        pass

    def getresponse(self):
        class R:
            status = 403

            def read(self) -> bytes:
                return b"Forbidden: Invalid bearer token"

        return R()

    def close(self) -> None:
        pass


class TestFetch:
    def test_timeout_is_its_own_word(self, monkeypatch) -> None:
        monkeypatch.setattr(http.client, "HTTPConnection", _SilentConnection)
        got = admin_api.fetch(
            admin_url="http://127.0.0.1:3903",
            token="t",
            method="GET",
            path="/metrics",
            timeout=0.1,
        )
        assert got == (None, "timeout")

    def test_refused_token_is_forbidden(self, monkeypatch) -> None:
        monkeypatch.setattr(http.client, "HTTPConnection", _ForbiddenConnection)
        got = admin_api.fetch(
            admin_url="http://127.0.0.1:3903",
            token="t",
            method="GET",
            path="/metrics",
            timeout=0.1,
        )
        assert got == (None, "forbidden")


# ---- test-hunt round: refusals, the token file, and the percentile's edge ----


class _Answers(_Garage):
    """``_Garage`` with chosen raw bodies for some paths."""

    def __init__(self, bodies: dict[str, str]) -> None:
        super().__init__()
        self.bodies = bodies

    def __call__(self, **kwargs):
        if kwargs["path"] in self.bodies:
            self.calls.append(
                (
                    kwargs["method"],
                    kwargs["path"],
                    kwargs["timeout"],
                    None,
                    kwargs["token"],
                )
            )
            return self.bodies[kwargs["path"]], None
        return super().__call__(**kwargs)


class TestHuntedEdges:
    def test_two_nodes_answering_is_refused_not_one_picked(self) -> None:
        # node=self must answer for one node. Mutation: ``len(success) != 1`` ->
        # ``< 1``: killed (the unpack raises instead of returning bad_body).
        two = {"success": {"a": _NODE_STATS["success"]["6a8e08af2aab1083"]}}
        two["success"]["b"] = two["success"]["a"]
        assert writes.parse_node_statistics(two) == "bad_body"

    def test_an_admin_url_without_a_token_asks_nothing(
        self, tmp_path, monkeypatch
    ) -> None:
        # Mutation: the guard checks admin_url only: killed (three calls, empty token).
        garage = _Garage()
        monkeypatch.setattr(admin_api, "fetch", garage)
        cfg = _config(tmp_path, "")
        cfg = dataclasses.replace(cfg, admin_token="")
        r = writes.take_reading(cfg)
        assert garage.calls == []
        assert r.reason("node_stats") == "not_configured"

    def test_a_body_that_is_not_json_is_bad_body_and_the_rest_still_read(
        self, tmp_path, monkeypatch
    ) -> None:
        # A proxy's HTML error page on 200. Mutation: JSONDecodeError not caught:
        # killed (take_reading raises).
        stats_path = "/v2/GetNodeStatistics?node=self"
        monkeypatch.setattr(admin_api, "fetch", _Answers({stats_path: "<html>"}))
        r = writes.take_reading(_config(tmp_path, ""))
        assert r.failed == (GarageWritesFailure("node_stats", "bad_body"),)
        assert r.busy_workers == 2 and r.counters is not None

    def test_a_garage_toml_that_does_not_parse_is_bad_body(
        self, tmp_path, monkeypatch
    ) -> None:
        # Mutation: TOMLDecodeError reads "unreadable": killed (remedy would say chmod).
        monkeypatch.setattr(admin_api, "fetch", _Garage())
        r = writes.take_reading(_config(tmp_path, "disable_merkle_updater = \n"))
        assert (r.merkle_disabled, r.reason("garage_toml")) == (None, "bad_body")

    def test_metrics_token_file_found_in_secrets_beside_garage_toml(
        self, tmp_path, monkeypatch
    ) -> None:
        # The container path is unreadable on the host; the rootless secrets/ copy is.
        # Mutation: metrics_token_file ignored: killed (the admin token goes to /metrics).
        (tmp_path / "secrets").mkdir()
        (tmp_path / "secrets" / "metrics_token").write_text("filetok\n")
        garage = _Garage()
        monkeypatch.setattr(admin_api, "fetch", garage)
        toml = '[admin]\nmetrics_token_file = "/run/secrets/metrics_token"\n'
        writes.take_reading(_config(tmp_path, toml))
        assert {c[1]: c[4] for c in garage.calls}["/metrics"] == "filetok"

    def test_the_high_percentile_lands_in_the_bucket_that_reaches_95_percent(
        self,
    ) -> None:
        # 100 new writes: exactly 95 in the 10 ms bucket, 5 slower. p95 is 10 ms.
        # Mutation: ``seen >= q * total`` -> ``>``: killed (reads 100 ms).
        a = Histogram(0, 0.0, ((0.01, 0), (0.1, 0)))
        b = Histogram(100, 1.0, ((0.01, 95), (0.1, 5)))
        r = writes.rates(
            _reading(Counters(0.0, a, 0, 0, a, a, 0)),
            _reading(Counters(10.0, b, 0, 0, b, b, 0)),
        )
        assert r is not None and r.s3_write_high_ms == pytest.approx(10.0)


class _Answering(_SilentConnection):
    """Answers with ``status``; records the timeout each connection was opened with."""

    status = 500
    opened: list[float] = []

    def __init__(self, host: str, port: int, timeout: float) -> None:
        super().__init__(host, port, timeout)
        _Answering.opened.append(timeout)

    def request(self, *args, **kwargs) -> None:
        pass

    def getresponse(self):
        status = self.status

        class R:
            def __init__(self) -> None:
                self.status = status

            def read(self) -> bytes:
                return b"Internal error"

        return R()

    def close(self) -> None:
        pass


class TestFetchHunted:
    def test_a_server_error_is_http_error_and_the_timeout_reaches_the_socket(
        self, monkeypatch
    ) -> None:
        # Mutation: non-2xx accepted: killed (the 500's body comes back as data).
        # Mutation: _request opens with its own 15 s: killed (opened with 15.0).
        _Answering.opened = []
        monkeypatch.setattr(http.client, "HTTPConnection", _Answering)
        got = admin_api.fetch(
            admin_url="http://127.0.0.1:3903",
            token="t",
            method="GET",
            path="/metrics",
            timeout=0.25,
        )
        assert got == (None, "http_error")
        assert _Answering.opened == [0.25]
