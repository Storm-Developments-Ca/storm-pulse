"""Transport-failure taxonomy for the hand-rolled S3 client.

A raw ``OSError``/``socket.timeout`` must never escape ``GarageS3Client``:
callers declare their failure contracts in terms of ``S3Error``, and the
clear-bucket leak trail depends on the exception staying in-family.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from stormpulse.garage.s3 import GarageS3Client, S3Error


def _closed_port() -> int:
    """Grab an ephemeral port and release it, so nothing is listening there."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_connection_refused_raises_s3error_not_oserror() -> None:
    client = GarageS3Client(
        endpoint=f"http://127.0.0.1:{_closed_port()}",
        region="garage",
        access_key="GKTEST",
        secret_key="secret",
    )
    with pytest.raises(S3Error, match="transport error"):
        client.list_objects_v2("some-bucket")


@contextmanager
def _stub_s3(retry_after: str | None) -> Iterator[str]:
    """Throwaway listener on an ephemeral port answering every request 503 SlowDown."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b"<Error><Code>SlowDown</Code><Message>busy</Message></Error>"
            self.send_response(503)
            if retry_after is not None:
                self.send_header("Retry-After", retry_after)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _list_error(endpoint: str, timeout: float = 30.0) -> S3Error:
    client = GarageS3Client(
        endpoint=endpoint,
        region="garage",
        access_key="GKTEST",
        secret_key="secret",
        timeout=timeout,
    )
    with pytest.raises(S3Error) as caught:
        client.list_objects_v2("some-bucket")
    return caught.value


def test_503_with_retry_after_carries_the_seconds() -> None:
    with _stub_s3("7") as endpoint:
        err = _list_error(endpoint)
    assert err.status == 503
    assert err.retry_after_s == 7.0


def test_retry_after_is_a_float_and_ignores_surrounding_space() -> None:
    # http.client keeps a header's trailing space; the field value is still 7.
    with _stub_s3("7 ") as endpoint:
        err = _list_error(endpoint)
    assert type(err.retry_after_s) is float
    assert err.retry_after_s == 7.0


def test_503_without_retry_after_carries_none() -> None:
    with _stub_s3(None) as endpoint:
        err = _list_error(endpoint)
    assert err.status == 503
    assert err.retry_after_s is None


@pytest.mark.parametrize(
    "value", ["Wed, 21 Oct 2026 07:28:00 GMT", "7.5", "inf", "-7", "", "²"]
)
def test_malformed_retry_after_carries_none(value: str) -> None:
    with _stub_s3(value) as endpoint:
        err = _list_error(endpoint)
    assert err.status == 503
    assert err.retry_after_s is None


def test_transport_timeout_carries_none() -> None:
    # A listener that never accepts: the connect lands in the backlog, the read times out.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        err = _list_error(f"http://127.0.0.1:{sock.getsockname()[1]}", timeout=0.2)
    assert err.status is None
    assert err.retry_after_s is None
