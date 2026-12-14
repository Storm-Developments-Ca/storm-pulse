"""The integration declaration surface (CORE-007 runtime loader).

External adapters declare with these types only; the loader translates them to
the internal registry. Foundation-pure (Fn8). Mirrors ``CommandSpec``,
``ParamDef`` and ``JobOutcome`` with their validations. ``command_specs_digest``
runs identically at release and load, so it cannot drift; handlers are pinned
by the package digest.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, is_dataclass
from typing import Any, Literal, NoReturn, Protocol

from stormpulse.sdk.readiness import Capability, CapabilityStatus
from stormpulse.sdk.wizard import IntegrationWizard

SdkCommandMode = Literal["subprocess", "job", "refresh"]

_CREDENTIAL_NAME_RE = re.compile(r"secret|password|token|passphrase", re.IGNORECASE)
# The agent's cap on a job's retry window (CORE-012 d3); mirrors config.commands.
_RETRY_WINDOW_MAX_S = 600


class SdkConfigError(Exception):
    """Raised by an adapter's ``parse_config`` to soft-disable itself on invalid
    config. The host maps this to its internal config-error type; the adapter and
    every sibling stay up. The adapter never imports the host's config module, so
    this is the SDK-level signal for "this section is misconfigured"."""


@dataclass(frozen=True, slots=True)
class SdkParamDef:
    """An overridable command placeholder. Mirror of ``config.ParamDef``: either
    ``pattern`` or ``max_bytes`` must be set, and a credential-shaped name must
    set ``secret=True`` (which redacts the value from event and log context).
    ``schema`` is a JSON blob's declared shape in the host's vocabulary; the host
    walks it at load (a bad one soft-disables the adapter) and keeps it out of
    ``command_specs_digest``."""

    placeholder: str
    default: Any
    pattern: str | None = None
    description: str = ""
    max_bytes: int | None = None
    secret: bool = False
    schema: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.pattern is None and self.max_bytes is None:
            raise ValueError(
                f"SdkParamDef {self.placeholder!r}: must set pattern or max_bytes "
                "(unvalidated params are a footgun)"
            )
        if self.schema is not None and (
            self.pattern is not None or self.max_bytes is None
        ):
            raise ValueError(
                f"SdkParamDef {self.placeholder!r}: schema needs max_bytes and excludes pattern"
            )
        if not self.secret and _CREDENTIAL_NAME_RE.search(self.placeholder):
            raise ValueError(
                f"SdkParamDef {self.placeholder!r}: credential-shaped name requires "
                "secret=True (redacts it from event and log context)"
            )


@dataclass(frozen=True, slots=True)
class SdkJobOutcome:
    """A job handler's result; mirror of ``commands.jobs.JobOutcome``. ``failure_reason``
    is a string (the SDK imports nothing from the host, CORE-000): a known
    ``FailureReason`` name passes through, any other word rides as
    ``integration_failed`` with the word in ``error.code``. ``retry_after_s`` asks
    to run again after that many seconds, ``stderr`` naming why (CORE-012 d1)."""

    success: bool
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    failure_reason: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)
    retry_after_s: int | None = None

    def __post_init__(self) -> None:
        if self.retry_after_s is None:
            return
        if self.success:
            raise ValueError("SdkJobOutcome: a success cannot ask to run again")
        if type(self.retry_after_s) is not int or self.retry_after_s < 1:
            raise ValueError(
                f"SdkJobOutcome: retry_after_s must be a whole number of seconds >= 1, "
                f"got {self.retry_after_s!r}"
            )


class SdkProgress(Protocol):
    """Progress reporter a job handler is called with. The host opens each attempt
    with ``"starting"``; a handler may send its own, which goes out as ``"running"``
    (CORE-017 d3). ``bytes_freed`` is keyword-only for
    space-reclaiming jobs; the byte-moving ``transfer`` channel is deferred until
    an external consumer needs it (no v1 consumer moves bytes through a job)."""

    async def __call__(
        self,
        stage: str,
        current: int,
        total: int | None,
        message: str,
        *,
        bytes_freed: int | None = None,
    ) -> None: ...


# An async job body: given the progress reporter, run and return a typed outcome.
SdkJobHandler = Callable[[SdkProgress], Awaitable[SdkJobOutcome]]

# A "job" command's lazy handler thunk: given validated runtime params, build the
# job handler (or None when unservable on this host). Mirror of the internal
# ``CommandHandler`` factory shape.
SdkCommandHandler = Callable[[dict[str, Any]], "SdkJobHandler | None"]


@dataclass(frozen=True, slots=True)
class SdkCommandSpec:
    """A command an adapter contributes; full-parity mirror of ``config.CommandSpec``.
    ``subprocess`` runs an absolute-path argv; ``job`` carries a ``handler`` and
    may declare ``result``, the dataclass its ``extras`` fill (CORE-011 d9, outside
    the digest), and ``retry_window_s``, spanning all attempts while ``timeout``
    stays per attempt (CORE-012 d3). Illegal combinations fail at construction,
    exactly as the internal spec does."""

    group: str
    command: list[str]
    timeout: int
    mode: SdkCommandMode = "subprocess"
    requires_confirmation: bool = False
    description: str = ""
    sensitive_output: bool = False
    read_only: bool = False
    self_reconciling: bool = False
    handler: SdkCommandHandler | None = None
    params: dict[str, SdkParamDef] = field(default_factory=dict)
    result: type | None = None
    retry_window_s: int | None = None

    def __post_init__(self) -> None:
        if self.mode == "job":
            if self.handler is None:
                self._fail("mode 'job' requires a handler")
        elif self.handler is not None:
            self._fail(f"mode {self.mode!r} must not carry a handler")
        if self.retry_window_s is not None and not (
            self.mode == "job"
            and type(self.retry_window_s) is int
            and 1 <= self.retry_window_s <= _RETRY_WINDOW_MAX_S
        ):
            self._fail(
                f"retry_window_s must be 1..{_RETRY_WINDOW_MAX_S} seconds on a "
                f"'job' command, got {self.retry_window_s!r} on mode {self.mode!r}"
            )
        if self.result is not None and not (
            self.mode == "job" and is_dataclass(self.result)
        ):
            self._fail(
                "result must be a dataclass on a "
                f"'job' command, got {self.result!r} on mode {self.mode!r}"
            )
        if self.mode == "subprocess" and (
            not self.command or not self.command[0].startswith("/")
        ):
            self._fail(
                "mode 'subprocess' requires an absolute binary path as command[0]"
            )

    def _fail(self, problem: str) -> NoReturn:
        raise ValueError(f"SdkCommandSpec {self.command!r}: {problem}")


@dataclass(frozen=True, slots=True)
class SdkDeploySubject:
    """A deploy subject an Integration contributes (CORE-005 D14, CORE-009 D10).

    Field names mirror `[investigate.deploy.<subject>]`, which overrides this
    field by field. Data, not a command: nothing binds to it, so it is outside
    `command_specs_digest`. The operator's table and `enabled = false` win.
    """

    subject: str
    units: tuple[str, ...]
    expected_root: str
    search_roots: tuple[str, ...]
    ports: tuple[int, ...] = ()
    max_depth: int | None = None
    max_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class SdkComponent:
    """One versioned piece of the node an Integration declares at register
    (CORE-011 d7): the daemon it fronts, the package it ships. ``digest`` is
    ``""`` where the component has none. Data only, outside ``command_specs_digest``."""

    name: str
    version: str
    digest: str


_EVENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# Stamped by the agent on every event; a declaration may not claim one.
_EVENT_ENVELOPE = frozenset({"ts", "source", "kind", "seq", "trigger", "command_ref"})


@dataclass(frozen=True, slots=True)
class SdkEventSource:
    """An event source an Integration feeds onto ``events.batch`` (CORE-011 d6).

    ``kinds`` maps each kind to the only fields its events may carry; any other
    field refuses the event at the agent. ``spool_dir``, absolute and normalised,
    is where the emitter writes segments (``integration_events.segment``). Data
    only, outside ``command_specs_digest``; the activation grant admits it."""

    source: str
    kinds: Mapping[str, tuple[str, ...]]
    spool_dir: str

    def __post_init__(self) -> None:
        problem = self._names_problem() or self._spool_problem()
        if problem is not None:
            self._fail(problem)

    def _names_problem(self) -> str | None:
        fields = [f for fields in self.kinds.values() for f in fields]
        names = [self.source, *self.kinds, *fields]
        bad = [n for n in names if not _EVENT_NAME_RE.match(n)]
        claimed = sorted(set(fields) & _EVENT_ENVELOPE)
        checks = (
            (bad, f"names must match {_EVENT_NAME_RE.pattern}: {bad}"),
            (not self.kinds, "declares no kinds"),
            (claimed, f"envelope fields are stamped by the agent: {claimed}"),
        )
        return next((problem for hit, problem in checks if hit), None)

    def _spool_problem(self) -> str | None:
        path = self.spool_dir
        unnormal = posixpath.normpath(path) != path or ".." in path.split("/")
        checks = (
            (not path.startswith("/"), "spool_dir must be an absolute path"),
            (unnormal, "spool_dir must be normalised, with no '..'"),
            (path == "/", "spool_dir may not be the root directory"),
        )
        return next((problem for hit, problem in checks if hit), None)

    def _fail(self, problem: str) -> NoReturn:
        raise ValueError(f"SdkEventSource {self.source!r}: {problem}")


@dataclass(frozen=True, slots=True)
class SdkIntegration:
    """A declared external integration (CORE-007). Required core is ``id``,
    ``parse_config``, ``enabled``; every other capability is opt-in. The loader
    translates this into the internal ``registry.Integration``, and exposes
    ``specs`` to command dispatch only when the package holds a sealed
    ``command_contributor`` grant whose ``command_specs_digest`` still matches."""

    id: str
    parse_config: Callable[[dict[str, Any]], Any]
    enabled: Callable[[Any], bool]
    preconditions: Callable[[Any], str | None] | None = None
    specs: Callable[[Any], dict[str, SdkCommandSpec]] | None = None
    capabilities: tuple[Capability, ...] | None = None
    readiness: Callable[[Any], tuple[CapabilityStatus, ...]] | None = None
    # Optional setup wizard (CORE-007 D5), driven by `stormpulse integration init
    # <id>` through the host engine, so external adapters configure like built-ins.
    wizard: IntegrationWizard | None = None
    # Optional deploy subjects from the parsed config (CORE-005 D14). Data only:
    # never digest-covered, overridable by [investigate.deploy.<subject>].
    deploy_subjects: Callable[[Any], tuple[SdkDeploySubject, ...]] | None = None
    # Optional components this Integration declares on every register (CORE-011
    # d7), from its parsed config and latest state blob: read-only, no I/O,
    # outside the digest.
    components: Callable[[Any, object], tuple[SdkComponent, ...]] | None = None
    # Optional event source (CORE-011 d6): static, so the artifact can publish
    # it without a config; outside the digest; fed through its spool directory.
    event_source: SdkEventSource | None = None


def canonical_digest(payload: Any) -> str:
    """The one hashing convention in this codebase: ``sha256:`` over key-sorted,
    separator-canonical, ASCII-escaped JSON.

    Shared so a second surface needs no second convention (CORE-008 decision
    3). Callers own the payload; equal payloads hash equal on any host.
    """
    return (
        "sha256:" + hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
    )


def canonical_json(payload: Any) -> str:
    """The one canonical JSON encoder: key-sorted, compact, ASCII-escaped, no NaN.

    Fitness Function 15 keeps every other compact ``sort_keys`` encoder out of
    the agent, so a signed or digested byte string has exactly one spelling.
    """
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def command_specs_digest(specs: Mapping[str, SdkCommandSpec]) -> str:
    """Canonical ``sha256:`` digest of the declarative command surface.

    Covers every field an allow rule binds to (name, group, argv, timeout, mode,
    flags, param validators, a retry window only when set, so older specs hash
    unchanged); excludes descriptions and the handler (pinned by the package
    digest). Sorted, key-sorted, separator-canonical JSON: author and host agree."""
    canon = [
        {
            **(
                {"retry_window_s": spec.retry_window_s}
                if spec.retry_window_s is not None
                else {}
            ),
            "name": name,
            "group": spec.group,
            "command": list(spec.command),
            "timeout": spec.timeout,
            "mode": spec.mode,
            "requires_confirmation": spec.requires_confirmation,
            "sensitive_output": spec.sensitive_output,
            "read_only": spec.read_only,
            "self_reconciling": spec.self_reconciling,
            "params": {
                pname: {
                    "pattern": pdef.pattern,
                    "max_bytes": pdef.max_bytes,
                    "secret": pdef.secret,
                    "default": pdef.default,
                }
                for pname, pdef in sorted(spec.params.items())
            },
        }
        for name, spec in sorted(specs.items())
    ]
    return canonical_digest(canon)
