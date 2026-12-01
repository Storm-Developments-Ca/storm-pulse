"""Strict per-format parsers for log lines.

Each parser takes one raw line and returns a parsed dict, ``DECLINED`` for a
line it read and leaves out by rule, or ``None`` for a line it could not read.
Regex or structured JSON only - never eval, exec, or interpret content.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any, Final, cast

from stormpulse.logging.s3_op import classify_s3_op, split_bucket_key

MAX_LINE_BYTES = 4096


class Declined:
    """A line the parser read and leaves out by rule; ``None`` is a failed read."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "DECLINED"


DECLINED: Final = Declined()
Parsed = dict[str, Any] | Declined | None


def _truncate(line: str, max_bytes: int = MAX_LINE_BYTES) -> tuple[str, bool]:
    """Truncate a line to max_bytes UTF-8 bytes. Returns (line, was_truncated)."""
    encoded = line.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return line, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


# Garage S3 access log format:
#   2026-04-10T13:23:51.766230Z  INFO garage_api_common::generic_server: 192.0.2.10 (via [::1]:37780) (key GKdeadbeef1234567890abcdef) HEAD /usr-0-example-bucket
_GARAGE_S3_RE = re.compile(
    r"(?P<ts>\S+)\s+INFO\s+garage_api_common::generic_server:\s+"
    r"(?P<ip>\S+)\s+\(via\s+(?P<proxy>[^)]+)\)\s+"
    r"(?:\(key\s+(?P<key_id>[A-Za-z0-9]+)\)\s+)?"
    r"(?P<method>[A-Z]+)\s+"
    r"(?P<path>\S+)\s*$"
)

# Garage v2.3.0+ error line, logged after the handler answers; only it says whether the named key signed. 5xx at WARN.
#   2026-04-10T13:23:52.001Z  INFO garage_api_common::generic_server: error 404 Not Found, Key not found in response to 192.0.2.10 (via [::1]:37780) (key GK...) HEAD /bucket/object
_GARAGE_S3_ERROR_RE = re.compile(
    r"(?P<ts>\S+)\s+(?:INFO|WARN)\s+garage_api_common::generic_server:\s+"
    r"error\s+(?P<status>\d{3})\b.*\s+in response to\s+"
    r"(?P<ip>\S+)\s+\(via\s+(?P<proxy>[^)]+)\)\s+"
    r"(?:\(key\s+(?P<key_id>[A-Za-z0-9]+)\)\s+)?"
    r"(?P<method>[A-Z]+)\s+"
    r"(?P<path>\S+)\s*$"
)

# Until Deuxfleurs/garage#1603 runs on every node: Garage names the key from
# the Authorization header only, so a presigned request's line has no
# "(key ...)". Its key id leads X-Amz-Credential.
_PRESIGNED_KEY_RE = re.compile(
    r"[?&]X-Amz-Credential=([A-Za-z0-9]+)(?:%2F|/)", re.IGNORECASE
)

_GARAGE_ADMIN_RE = re.compile(
    r"(?P<ts>\S+)\s+INFO\s+garage_api_admin::api_server:\s+"
    r"(?:Proxied|Internal)\s+admin\s+API\s+request:\s+"
    r"(?P<operation>\S+)\s*$"
)

# Only ship mutating admin operations. The agent's own garage_refresh
# polls GetBucketInfo/ListKeys/GetClusterStatus every 30s - that's
# noise, not operator-initiated activity worth tracking.
_GARAGE_ADMIN_MUTATIONS: frozenset[str] = frozenset(
    {
        "CreateBucket",
        "DeleteBucket",
        "UpdateBucket",
        "CreateKey",
        "DeleteKey",
        "UpdateKey",
        "AllowBucketKey",
        "DenyBucketKey",
        "ApplyClusterLayout",
    }
)


def _line_key_id(m: re.Match[str]) -> str:
    """The key Garage logged, else the one a presigned query names, else ''."""
    if m.group("key_id"):
        return m.group("key_id")
    presigned = _PRESIGNED_KEY_RE.search(m.group("path"))
    return presigned.group(1) if presigned else ""


def parse_garage_s3(line: str) -> Parsed:
    """Parse a Garage S3 access log line.

    ``DECLINED`` for a request naming no key and for a read-only admin
    poll; ``None`` for a line matching no known Garage shape.
    """
    stripped = _ANSI_ESCAPE_RE.sub("", line.rstrip("\r\n"))
    # Docker source prepends its own timestamp. Strip it only when the
    # remainder still begins with a timestamp (the original Garage one).
    docker_prefix = _DOCKER_TS_RE.match(stripped)
    if docker_prefix is not None and _DOCKER_TS_RE.match(docker_prefix.group(2)):
        stripped = docker_prefix.group(2)
    truncated_line, truncated = _truncate(stripped)

    # The S3 access log format first (tenant-facing requests), then the
    # error line the same request leaves when it failed: one row each, the
    # second carrying the status the first cannot know yet.
    m = _GARAGE_S3_RE.fullmatch(truncated_line)
    status: int | None = None
    if m is None:
        m = _GARAGE_S3_ERROR_RE.fullmatch(truncated_line)
        if m is not None:
            status = int(m.group("status"))
    key_id = _line_key_id(m) if m is not None else ""
    # A line naming no key attributes to no account: declined, never shipped.
    if m is not None and not key_id:
        return DECLINED
    if m is not None:
        # The raw path stops here: the operation name and the split segments
        # ride, the query string (a presigned URL's signature) never does.
        path = m.group("path")
        method = m.group("method")
        bucket, object_key = split_bucket_key(path)
        s3_op = classify_s3_op(method, path)

        message = f"{s3_op} {bucket}" if bucket else s3_op
        if status is not None:
            message = f"{message} -> {status}"

        return {
            "ts": m.group("ts"),
            "level": "info" if status is None or status < 500 else "warning",
            "message": message,
            "peer_ip": m.group("ip"),
            "proxy": m.group("proxy"),
            "key_id": key_id,
            "method": method,
            "s3_op": s3_op,
            "bucket": bucket,
            "object_key": object_key,
            "response_code": status,
            "truncated": truncated,
        }

    # Fall back to mutating admin API operations only.
    # Read-only polls (GetBucketInfo, ListKeys, etc.) are declined - the
    # agent's own garage_refresh generates these every 30s.
    am = _GARAGE_ADMIN_RE.fullmatch(truncated_line)
    if am is not None:
        operation = am.group("operation")
        if operation not in _GARAGE_ADMIN_MUTATIONS:
            return DECLINED
        return {
            "ts": am.group("ts"),
            "level": "info",
            "message": operation,
            "peer_ip": "",
            "proxy": "",
            "key_id": "",
            "method": "ADMIN",
            "s3_op": "",
            "bucket": "",
            "object_key": "",
            "response_code": None,
            "truncated": truncated,
        }

    return None


_STORMPULSE_REQUIRED = {"ts", "level", "message", "event_type"}


def parse_stormpulse(line: str) -> dict[str, Any] | None:
    """Parse a Storm Pulse structured JSON log line.

    Expects one JSON object per line with at least ts/level/message/event_type.
    Returns ``None`` for malformed JSON or missing required fields.
    """
    stripped = line.rstrip("\r\n").strip()
    if not stripped:
        return None

    truncated_line, truncated = _truncate(stripped)
    try:
        obj = json.loads(truncated_line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None

    missing = _STORMPULSE_REQUIRED - obj.keys()
    if missing:
        return None

    # Copy only primitive/JSON-safe fields to prevent shipping untyped Python objects
    result: dict[str, Any] = {
        "ts": obj["ts"],
        "level": obj["level"],
        "message": obj["message"],
        "event_type": obj["event_type"],
        "truncated": truncated,
    }
    for optional_key in ("command", "success", "duration_ms", "detail"):
        if optional_key in obj:
            result[optional_key] = obj[optional_key]
    return result


_CADDY_REQUIRED = {"ts", "request", "status"}
_CERT_LOGGER_PREFIX = "tls"
_DOCKER_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\s+(.*)$")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_UA_BROWSER_RE = re.compile(
    r"(Firefox|Chrome|Safari|Edge|Opera|curl|wget|Go-http-client|python-requests)/[\d.]+"
)


def _summarize_user_agent(ua: str) -> str:
    """Pick a short tag from a User-Agent header (e.g. 'Firefox/134.0')."""
    if not ua:
        return ""
    m = _UA_BROWSER_RE.search(ua)
    return m.group(0) if m else ua[:40]


def _ts_iso(raw_ts: Any) -> str:
    """Render Caddy's ``ts`` field (unix epoch number or preformatted string)."""
    if isinstance(raw_ts, (int, float)):
        return datetime.fromtimestamp(float(raw_ts), tz=UTC).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ",
        )
    return str(raw_ts)


def _parse_cert_event(obj: dict[str, Any], *, truncated: bool) -> dict[str, Any] | None:
    """Parse a certmagic lifecycle event, or ``None`` if ``obj`` isn't one.

    certmagic logs lifecycle events under loggers like 'tls.obtain',
    'tls.cache.maintenance', etc. They have 'msg' but no 'request'. Pass
    them through with cert-relevant fields preserved; the control plane
    classifies which ones are cert_obtained / cert_renewed / cert_failed.
    """
    logger_name = obj.get("logger")
    msg = obj.get("msg")
    if (
        "request" in obj
        or not isinstance(logger_name, str)
        or not logger_name.startswith(_CERT_LOGGER_PREFIX)
        or not isinstance(msg, str)
        or not msg
    ):
        return None
    raw_ts = obj.get("ts")
    if raw_ts is None:
        return None
    names = obj.get("names")
    return {
        "ts": _ts_iso(raw_ts),
        "level": str(obj.get("level", "info")),
        "message": msg,
        "logger": logger_name,
        "msg": msg,
        "identifier": str(obj.get("identifier") or ""),
        "names": names if isinstance(names, list) else None,
        "error": str(obj.get("error") or ""),
        "truncated": truncated,
    }


def _request_user_agent(request: dict[str, Any]) -> str:
    """Pull the first User-Agent header value out of a request object."""
    headers_raw = request.get("headers") or {}
    headers: dict[str, Any] = (
        cast(dict[str, Any], headers_raw) if isinstance(headers_raw, dict) else {}
    )
    ua_list = headers.get("User-Agent") or []
    return str(ua_list[0]) if isinstance(ua_list, list) and ua_list else ""


def _parse_access_log(obj: dict[str, Any], *, truncated: bool) -> dict[str, Any] | None:
    """Parse a Caddy access-log object into the shipped row shape."""
    missing = _CADDY_REQUIRED - obj.keys()
    if missing:
        return None

    request_raw = obj.get("request", {})
    if not isinstance(request_raw, dict):
        return None
    request: dict[str, Any] = cast(dict[str, Any], request_raw)

    method = request.get("method", "") or ""
    uri = request.get("uri", "") or ""
    # Retained for existing path-style egress consumers; not proof of S3 routing.
    bucket, _ = split_bucket_key(uri)
    host = request.get("host", "") or ""
    peer_ip = request.get("remote_ip", "") or request.get("client_ip", "") or ""
    status = obj.get("status", 0)

    ua = _request_user_agent(request)
    ua_brief = _summarize_user_agent(ua)

    # A generic HTTP log has no routing context to identify an S3 operation.
    message = " ".join(p for p in (method, host) if p) + f" -> {status}"
    if ua_brief:
        message += f" ({ua_brief})"

    return {
        "ts": _ts_iso(obj.get("ts")),
        "level": obj.get("level", "info"),
        "message": message,
        "peer_ip": peer_ip,
        "method": method,
        "s3_op": "",
        "host": host,
        "bucket": bucket,
        "status": status,
        "user_agent": ua,
        "duration_ms": int(float(obj.get("duration", 0.0)) * 1000),
        "bytes_sent": obj.get("size", 0),
        "truncated": truncated,
    }


def parse_caddy_json(line: str) -> dict[str, Any] | None:
    """Parse a Caddy JSON log line: a cert lifecycle event or an access log.

    Tolerates an optional Docker ``--timestamps`` prefix so the same
    parser works for both file-source and docker-source ``caddy`` log
    groups. Builds a human-readable ``message`` summarising the request
    and lifts ``level`` from the JSON envelope.
    """
    stripped = line.rstrip("\r\n").strip()
    if not stripped:
        return None

    docker_prefix = _DOCKER_TS_RE.match(stripped)
    if docker_prefix is not None:
        stripped = docker_prefix.group(2)

    truncated_line, truncated = _truncate(stripped)
    try:
        parsed = json.loads(truncated_line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    obj: dict[str, Any] = cast(dict[str, Any], parsed)

    cert_event = _parse_cert_event(obj, truncated=truncated)
    if cert_event is not None:
        return cert_event
    return _parse_access_log(obj, truncated=truncated)


def parse_docker_raw(line: str) -> dict[str, Any] | None:
    """Parse a Docker ``--timestamps`` log line.

    Docker prefixes each line with an RFC3339Nano timestamp followed by
    whitespace and the container's original log output. Returns ``None``
    when the leading timestamp is missing. ANSI escape sequences in the
    message body are stripped - many containers emit terminal colors
    that are unreadable in a web UI.
    """
    stripped = line.rstrip("\r\n")
    if not stripped:
        return None
    truncated_line, truncated = _truncate(stripped)
    m = _DOCKER_TS_RE.match(truncated_line)
    if m is None:
        return None
    return {
        "ts": m.group(1),
        "message": _ANSI_ESCAPE_RE.sub("", m.group(2)),
        "truncated": truncated,
    }


# Django application log format (a web app container's stdout):
#   2026-07-03 19:42:15,823 developer.pulse WARNING Adopt: bucket ...
# i.e. logging's default asctime plus "%(name)s %(levelname)s %(message)s".
_DJANGO_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})\s(?P<time>\d{2}:\d{2}:\d{2}),(?P<ms>\d{3})\s+"
    r"(?P<logger>[\w.]+)\s+"
    r"(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)\s"
    r"(?P<message>.*)$"
)


def parse_django(line: str) -> dict[str, Any] | None:
    """Parse a Django application log line from a docker source.

    Lifts ts/logger/level from the standard ``%(asctime)s %(name)s
    %(levelname)s %(message)s`` layout; the zoneless asctime is taken as UTC.
    Non-matching lines pass through like ``docker_raw``: dropping them would
    eat traceback bodies.
    """
    stripped = line.rstrip("\r\n")
    if not stripped:
        return None
    truncated_line, truncated = _truncate(stripped)

    docker = _DOCKER_TS_RE.match(truncated_line)
    if docker is not None:
        fallback_ts = docker.group(1)
        body = _ANSI_ESCAPE_RE.sub("", docker.group(2))
    else:
        fallback_ts = ""
        body = _ANSI_ESCAPE_RE.sub("", truncated_line)

    m = _DJANGO_RE.match(body)
    if m is not None:
        return {
            "ts": f"{m.group('date')}T{m.group('time')}.{m.group('ms')}Z",
            "level": m.group("level").lower(),
            "logger": m.group("logger"),
            "message": m.group("message"),
            "truncated": truncated,
        }
    if not fallback_ts:
        # No docker prefix and not a Django line: nothing to anchor the
        # entry's timestamp to.
        return None
    return {"ts": fallback_ts, "message": body, "truncated": truncated}


def parse_journald(line: str) -> dict[str, Any] | None:
    """Parse one ``journalctl --output=json`` record.

    A field lookup: ``__REALTIME_TIMESTAMP`` (epoch microseconds) and
    ``MESSAGE``. ``None`` for unusable records, including a non-UTF-8
    ``MESSAGE`` (a byte list), so a unit cannot inject arbitrary bytes.
    """
    stripped = line.rstrip("\r\n")
    if not stripped:
        return None
    try:
        record = json.loads(stripped)
    except (ValueError, TypeError):
        return None
    if not isinstance(record, dict):
        return None

    message = record.get("MESSAGE")
    if not isinstance(message, str):
        return None

    raw_ts = record.get("__REALTIME_TIMESTAMP")
    if not isinstance(raw_ts, str) or not raw_ts.isdigit():
        return None
    ts = datetime.fromtimestamp(int(raw_ts) / 1_000_000, tz=UTC)

    truncated_message, truncated = _truncate(message)
    return {
        "ts": ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "message": _ANSI_ESCAPE_RE.sub("", truncated_message),
        "truncated": truncated,
    }


PARSERS: dict[str, Any] = {
    "garage_s3": parse_garage_s3,
    "stormpulse": parse_stormpulse,
    "caddy_json": parse_caddy_json,
    "docker_raw": parse_docker_raw,
    "django": parse_django,
    "journald": parse_journald,
}
