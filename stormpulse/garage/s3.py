"""Purpose-built S3 client for Garage's localhost data plane.

``list_objects_v2``, ``delete_objects`` and ``head_bucket`` (credential
pre-flight); path-style, HTTP, no retries. No boto3: 30MB is the wrong shape
for an on-host agent. SigV4 is hand-rolled, verified against AWS's
``GET-vanilla`` vectors in ``tests/garage/test_s3_sigv4.py``.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote, urlparse
from xml.etree import ElementTree

logger = logging.getLogger(__name__)


_ALGORITHM = "AWS4-HMAC-SHA256"
_SERVICE = "s3"
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


@dataclass(frozen=True, slots=True)
class S3ObjectEntry:
    """A single object as returned by ListObjectsV2."""

    key: str
    size: int


@dataclass(frozen=True, slots=True)
class ListResult:
    """Result of one ListObjectsV2 page."""

    contents: list[S3ObjectEntry]
    is_truncated: bool
    next_continuation_token: str | None
    key_count: int


@dataclass(frozen=True, slots=True)
class MultipartUpload:
    """One in-flight multipart upload, as ListMultipartUploads reports it."""

    key: str
    upload_id: str


@dataclass(frozen=True, slots=True)
class MultipartListResult:
    """Result of one ListMultipartUploads page.

    In-flight uploads are invisible to ListObjectsV2 but their parts are
    resident on disk, so "the object list is empty" is NOT the same claim as
    "the bucket holds nothing". Anything treating an empty list as proof of an
    empty bucket has to consult this too.
    """

    uploads: list[MultipartUpload]
    is_truncated: bool


@dataclass(frozen=True, slots=True)
class S3ErrorEntry:
    """One per-object failure from a DeleteObjects response."""

    key: str
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class DeleteResult:
    """Result of one DeleteObjects request.

    ``errors`` is the load-bearing field - DeleteObjects returns HTTP 200
    even when individual objects failed. Callers MUST inspect ``errors``
    before treating the operation as successful.
    """

    deleted: list[str]
    errors: list[S3ErrorEntry]


class S3Error(Exception):
    """Raised when an S3 operation fails: a Garage HTTP error or a transport failure."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        code: str | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        # Seconds the server asked us to wait (Retry-After), None when it named none.
        self.retry_after_s = retry_after_s


class S3AuthError(S3Error):
    """Raised specifically for 403 / SignatureDoesNotMatch / InvalidAccessKeyId."""


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _derive_signing_key(
    secret: str, date_stamp: str, region: str, service: str
) -> bytes:
    """Derive the SigV4 signing key from the secret access key."""
    k_date = _hmac_sha256(("AWS4" + secret).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def _canonical_query_string(query_params: list[tuple[str, str]]) -> str:
    """Build the canonical query string per SigV4 rules.

    Sort by key (then value), URL-encode both, join with ``&``. Empty
    values are kept as ``key=`` per spec.
    """
    encoded = sorted((quote(k, safe=""), quote(v, safe="")) for k, v in query_params)
    return "&".join(f"{k}={v}" for k, v in encoded)


def _canonical_headers(headers: dict[str, str]) -> tuple[str, str]:
    """Return (canonical_headers_block, signed_headers_list)."""
    items = sorted((k.lower(), v.strip()) for k, v in headers.items())
    canonical = "".join(f"{k}:{v}\n" for k, v in items)
    signed = ";".join(k for k, _ in items)
    return canonical, signed


def _build_authorization(
    method: str,
    path: str,
    query_params: list[tuple[str, str]],
    headers: dict[str, str],
    body_sha256: str,
    access_key: str,
    secret_key: str,
    region: str,
    amz_date: str,
    date_stamp: str,
    service: str = _SERVICE,
) -> str:
    """Build the ``Authorization`` header value for one request.

    All inputs are pure data; no I/O. This is the function exercised by
    test vectors. ``service`` defaults to ``"s3"`` but is overridable so
    AWS's published test vectors (which use ``"service"``) can drive it.
    """
    canonical_query = _canonical_query_string(query_params)
    canonical_headers_block, signed_headers = _canonical_headers(headers)
    canonical_request = (
        f"{method}\n"
        f"{path}\n"
        f"{canonical_query}\n"
        f"{canonical_headers_block}\n"
        f"{signed_headers}\n"
        f"{body_sha256}"
    )
    canonical_request_hash = hashlib.sha256(
        canonical_request.encode("utf-8")
    ).hexdigest()

    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = (
        f"{_ALGORITHM}\n{amz_date}\n{credential_scope}\n{canonical_request_hash}"
    )

    signing_key = _derive_signing_key(secret_key, date_stamp, region, service)
    signature = hmac.new(
        signing_key,
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    return (
        f"{_ALGORITHM} "
        f"Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, "
        f"Signature={signature}"
    )


class GarageS3Client:
    """Synchronous S3 client narrow-scoped to the agent's needs.

    Synchronous because http.client is. Async callers wrap method calls
    in ``loop.run_in_executor`` - the methods are CPU-light and I/O-bound
    against localhost, so executor wrapping is appropriate.
    """

    def __init__(
        self,
        endpoint: str,
        region: str,
        access_key: str,
        secret_key: str,
        timeout: float = 30.0,
    ) -> None:
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(f"endpoint must use http or https, got {endpoint!r}")
        if not parsed.hostname:
            raise ValueError(f"endpoint missing host: {endpoint!r}")
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._region = region
        self._access_key = access_key
        self._secret_key = secret_key
        self._timeout = timeout

    # -- public S3 operations -------------------------------------------

    def head_bucket(self, bucket: str) -> None:
        """Validate credentials and bucket existence. Raises on failure."""
        self._signed_request("HEAD", f"/{bucket}", [], b"")

    def list_objects_v2(
        self,
        bucket: str,
        continuation_token: str | None = None,
        max_keys: int = 1000,
        prefix: str | None = None,
    ) -> ListResult:
        """One page of ListObjectsV2. Caller paginates via ``next_continuation_token``.

        ``prefix`` (optional) restricts results to keys under that prefix.
        No ``delimiter`` parameter - callers wanting a recursive walk
        (e.g. ``garage_walk_bucket_stats``) need every object beneath
        the prefix, not just the immediate children.
        """
        query: list[tuple[str, str]] = [("list-type", "2"), ("max-keys", str(max_keys))]
        if continuation_token:
            query.append(("continuation-token", continuation_token))
        if prefix:
            query.append(("prefix", prefix))
        body = self._signed_request("GET", f"/{bucket}", query, b"")
        return _parse_list_response(body)

    def delete_objects(self, bucket: str, keys: list[str]) -> DeleteResult:
        """DeleteObjects (multi-object delete). Up to 1000 keys per call.

        Returns a ``DeleteResult`` with ``errors`` populated for any per-
        object failures. HTTP 200 with non-empty errors is *not* success;
        callers must inspect both fields.
        """
        if not keys:
            return DeleteResult(deleted=[], errors=[])
        if len(keys) > 1000:
            raise ValueError(
                f"DeleteObjects accepts at most 1000 keys, got {len(keys)}"
            )
        xml_body = _build_delete_xml(keys)
        body = self._signed_request(
            "POST",
            f"/{bucket}",
            [("delete", "")],
            xml_body,
            content_type="application/xml",
        )
        return _parse_delete_response(body)

    def list_multipart_uploads(
        self, bucket: str, max_uploads: int = 1000
    ) -> MultipartListResult:
        """One page of ListMultipartUploads: the uploads ListObjectsV2 hides.

        Garage accepts multipart parts that push a bucket past its quota
        (verified against v2.3.0: an ordinary PUT past the cap is refused 403,
        an MPU part past the same cap is accepted 200), and reports their bytes
        only under ``unfinishedMultipartUpload*`` in the admin API. Over S3
        this is the only way to see them, and it works with whatever
        credentials the caller already holds.
        """
        query = [("uploads", ""), ("max-uploads", str(max_uploads))]
        body = self._signed_request("GET", f"/{bucket}", query, b"")
        return _parse_multipart_list_response(body)

    def abort_multipart_upload(self, bucket: str, key: str, upload_id: str) -> None:
        """Abort one in-flight multipart upload, freeing its parts.

        Destructive to an operation that may still be in progress, so callers
        must know the bucket is being torn down (the purge path) or that the
        upload is old enough to be garbage. Raises on failure.
        """
        self._signed_request(
            "DELETE", f"/{bucket}/{key}", [("uploadId", upload_id)], b""
        )

    # -- internals ------------------------------------------------------

    def _signed_request(
        self,
        method: str,
        path: str,
        query_params: list[tuple[str, str]],
        body: bytes,
        content_type: str | None = None,
    ) -> bytes:
        """Sign and execute a single S3 request. Returns response body bytes."""
        now = datetime.now(UTC)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        body_sha256 = hashlib.sha256(body).hexdigest() if body else _EMPTY_SHA256

        host_header = self._host
        if (self._scheme == "http" and self._port != 80) or (
            self._scheme == "https" and self._port != 443
        ):
            host_header = f"{self._host}:{self._port}"

        headers: dict[str, str] = {
            "Host": host_header,
            "X-Amz-Date": amz_date,
            "X-Amz-Content-SHA256": body_sha256,
        }
        if content_type:
            headers["Content-Type"] = content_type
        if body:
            headers["Content-Length"] = str(len(body))

        authorization = _build_authorization(
            method=method,
            path=path,
            query_params=query_params,
            headers=headers,
            body_sha256=body_sha256,
            access_key=self._access_key,
            secret_key=self._secret_key,
            region=self._region,
            amz_date=amz_date,
            date_stamp=date_stamp,
        )
        headers["Authorization"] = authorization

        canonical_query = _canonical_query_string(query_params)
        url_path = f"{path}?{canonical_query}" if canonical_query else path

        conn: http.client.HTTPConnection
        if self._scheme == "https":
            conn = http.client.HTTPSConnection(
                self._host, self._port, timeout=self._timeout
            )
        else:
            conn = http.client.HTTPConnection(
                self._host, self._port, timeout=self._timeout
            )
        try:
            conn.request(  # skylos: ignore[SKY-D216] host/port from operator-owned agent config
                method, url_path, body=body or None, headers=headers
            )
            response = conn.getresponse()
            response_body = response.read()
            status = response.status
            retry_after = response.getheader("Retry-After")
        except (OSError, http.client.HTTPException) as exc:
            # Transport failures join the S3Error taxonomy so callers' declared
            # failure contracts hold; a raw OSError must never escape the client.
            raise S3Error(f"{method} {path} -> transport error: {exc}") from exc
        finally:
            conn.close()

        if 200 <= status < 300:
            return response_body
        # Try to parse the S3 error envelope
        code, message = _parse_error_response(response_body)
        full_message = f"{method} {path} -> HTTP {status}: {code or 'Unknown'}: {message or 'no message'}"
        if status in (401, 403):
            raise S3AuthError(full_message, status=status, code=code)
        raise S3Error(
            full_message,
            status=status,
            code=code,
            retry_after_s=_retry_after_seconds(retry_after),
        )


def _retry_after_seconds(value: str | None) -> float | None:
    """Whole seconds from a Retry-After header; an HTTP date or anything else is None."""
    value = (value or "").strip()
    return float(value) if value.isascii() and value.isdigit() else None


def _build_delete_xml(keys: list[str]) -> bytes:
    """Build the DeleteObjects request body."""
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<Delete>"]
    for k in keys:
        # Minimal escaping - keys must not contain raw < > & in S3 anyway,
        # but we use ElementTree's text-escaping to be defensive.
        elem = ElementTree.Element("Key")
        elem.text = k
        escaped = ElementTree.tostring(elem, encoding="unicode")
        parts.append(f"<Object>{escaped}</Object>")
    parts.append("<Quiet>false</Quiet></Delete>")
    return "".join(parts).encode("utf-8")


def _strip_ns(tag: str) -> str:
    """Strip the S3 namespace prefix from an ElementTree tag."""
    if tag.startswith("{"):
        return tag.rsplit("}", 1)[-1]
    return tag


def _sub_texts(elem: ElementTree.Element) -> dict[str, str]:
    """Map each direct child's namespace-stripped tag to its non-empty text.

    Children with no text (containers) are skipped; a repeated tag keeps its
    last occurrence, matching the hand-rolled scans this replaces.
    """
    return {_strip_ns(sub.tag): sub.text for sub in elem if sub.text}


def _parse_list_response(body: bytes) -> ListResult:
    if not body:
        return ListResult(
            contents=[], is_truncated=False, next_continuation_token=None, key_count=0
        )
    root = ElementTree.fromstring(body)
    fields = _sub_texts(root)
    contents: list[S3ObjectEntry] = []
    for child in root:
        if _strip_ns(child.tag) != "Contents":
            continue
        entry = _sub_texts(child)
        key = entry.get("Key", "")
        if key:
            contents.append(S3ObjectEntry(key=key, size=int(entry.get("Size", 0))))
    key_count = int(fields.get("KeyCount", 0))
    return ListResult(
        contents=contents,
        is_truncated=fields.get("IsTruncated", "").strip().lower() == "true",
        next_continuation_token=fields.get("NextContinuationToken"),
        key_count=key_count or len(contents),
    )


def _parse_multipart_list_response(body: bytes) -> MultipartListResult:
    if not body:
        return MultipartListResult(uploads=[], is_truncated=False)
    root = ElementTree.fromstring(body)
    fields = _sub_texts(root)
    uploads: list[MultipartUpload] = []
    for child in root:
        if _strip_ns(child.tag) != "Upload":
            continue
        upload = _sub_texts(child)
        key = upload.get("Key", "")
        upload_id = upload.get("UploadId", "")
        if key and upload_id:
            uploads.append(MultipartUpload(key=key, upload_id=upload_id))
    return MultipartListResult(
        uploads=uploads,
        is_truncated=fields.get("IsTruncated", "").strip().lower() == "true",
    )


def _parse_delete_response(body: bytes) -> DeleteResult:
    if not body:
        return DeleteResult(deleted=[], errors=[])
    root = ElementTree.fromstring(body)
    deleted: list[str] = []
    errors: list[S3ErrorEntry] = []
    for child in root:
        tag = _strip_ns(child.tag)
        if tag == "Deleted":
            key = _sub_texts(child).get("Key", "")
            if key:
                deleted.append(key)
        elif tag == "Error":
            entry = _sub_texts(child)
            errors.append(
                S3ErrorEntry(
                    key=entry.get("Key", ""),
                    code=entry.get("Code", ""),
                    message=entry.get("Message", ""),
                )
            )
    return DeleteResult(deleted=deleted, errors=errors)


def _parse_error_response(body: bytes) -> tuple[str | None, str | None]:
    """Best-effort parse of the S3 error XML envelope. Returns (code, message)."""
    if not body:
        return None, None
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return None, body[:200].decode("utf-8", errors="replace")
    code: str | None = None
    message: str | None = None
    for child in root:
        tag = _strip_ns(child.tag)
        if tag == "Code" and child.text:
            code = child.text
        elif tag == "Message" and child.text:
            message = child.text
    return code, message
