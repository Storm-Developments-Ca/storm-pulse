# Protocol notes

What the agent says on the wire and what it expects back, in prose. The
[Protocol Specification](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Protocol-Specification) on the wiki is the
reference for message formats; `wire-contract.json` and `log-line-contract.json`
are the machine-readable truth, and `make check` fails when they drift.

## The connection, step by step

1. Agent connects **outbound** to the control plane's dedicated Pulse
   transport, e.g. `wss://pulse.example.com/ws/pulse/`. Caddy requires and verifies
   the agent's client certificate before proxying the WebSocket to Django.
2. Sends a `register` message (including its available commands list), then pushes metrics every 15s (CPU, memory, disk, load, containers).
3. Dashboard sends HMAC-signed commands. Agent verifies signature, nonce, and expiry before executing.
4. Commands run with `subprocess.run(shell=False)` from a whitelist of baked argv templates with absolute paths. Runtime parameters are typed and validated (pattern, byte cap or schema) before anything runs, and a parameter declared without a validator fails at construction. Two sign-off commands, `run_verify_block` and `run_apply_block`, are the deliberate exception. They hand HMAC-signed shell text from the dashboard to `/bin/bash -c`, so automation that no whitelist could express can still run. They ship sealed. The operator on the host opens them with `stormpulse signoff unseal` and an agent restart for a piece of work, and closes them with `stormpulse signoff seal` when it is done. A state directory the operator never unsealed, including a fresh, wiped or migrated one, is sealed. While the box is unsealed, the agent reports that to the dashboard with the time since it opened. A reseal stops the next command, even in the middle of a sequence.

## The envelope and `register`

The envelope is protocol v2. `register` names the versions this agent speaks
and its contract digest, and no loop starts until a `register.ok` picks one of
them; anything else (a `register.ok` without `protocol`, an `error`, silence
for 30 s) is refused and retried with backoff, never downgraded. A frame the
agent cannot accept (a version it does not speak, an unknown type, an
unreadable envelope) is answered with one `error` message carrying the reason
code and the refused type, never the payload, and the socket stays open. The
command MAC is HMAC-SHA256 over the whole envelope as compact canonical JSON
with `payload.hmac` removed, so `id`, `agent_id`, `ts`, `type` and every
payload field are signed; `wire-contract.json` carries golden vectors to check
a signer against.

`register` is the node's whole self-declaration, every field present on every
send (empty is `{}`, `[]` or `""`, never absent): the versions it speaks and
both contract digests, its commands, integrations, log groups and system
inventory, the hatch seal, the kernel `boot_id` and the process start
(`agent_started_at`, ISO-8601 UTC) so a reconnect is told from a reboot and
from a restart, `components` (the agent itself plus whatever each live
integration contributes, `{name, version, digest}`), and `in_flight`, the
request ids of started jobs still running from an earlier socket. Each integration entry is an `IntegrationReport`
(declared in `wire-contract.json`): its status and state, its
`command_specs_digest` (over the SDK specs, the bytes a grant pins) and
`commands_fenced`, null or the sentence saying why its commands were refused.

A state push is still a full snapshot, and each `integrations.<id>` entry
says how much to trust it: `generation` (climbs by one per push for the life
of the process, never rewinds on a reconnect), `complete` (false when a
listed bucket's `GetBucketInfo` failed in the last full read, so its absence
is a failed read, not a deletion), `last_full_read_at` (ISO-8601 UTC, `""`
before the first) and `changed_ids`, the ids re-read since the last
`metrics.ack` (hinted, diffed, full and post-mutation reads alike; a push that
gets no ack repeats them). Each Garage bucket carries its own `read_at`, the
moment its `GetBucketInfo` returned; a bucket carried forward from the cache
keeps its stamp.

The control plane acknowledges an accepted snapshot with
`metrics.ack {"push_id": "<metrics.push envelope id>"}`. This releases only the
reads included in that push; newer reads remain pending. Empty or unknown
acknowledgements cannot clear changes. Snapshot transmission continues without
waiting for an ack, and outstanding receipts are bounded.

Events are typed and sequenced. Every (source, kind) the agent emits is
declared once with the fields it may carry; an event carrying any other field
is refused whole, never stripped, and the buffer stamps `seq`, monotone per
process. The next `events.batch` carries one `dropped_events` naming what was
lost (`dropped`, buffer overflow; `undeclared`, events refused).

An integration can feed its own source. Its `SdkIntegration.event_source`
declares the source name, each kind's fields and an absolute spool directory.
The emitter, in any language, writes JSON-lines segments there (a
`{"schema": 1}` header, then one event per line) to a dot-named temp file and
renames it. The agent reads a segment only while its buffer has room, ships
the events on `events.batch` like any source, and deletes the segment once
every event it carried is acked, nacked or dropped. A restart re-reads what
was not deleted, so carry your own record id as a declared field to dedupe.
The spool must be a real directory owned by root or the agent, closed to
others and writable by the agent, fed by one source; otherwise the source is
refused at boot. A record is at most 1 KiB. The emitter bounds its own spool (64 MiB,
seven days, oldest first), since the agent reads only while the integration is
live.

A batch the control plane
refuses comes back as `events.batch.nack` with a reason: the agent drops it
(a malformed batch would be malformed again) and emits one `events_nacked`
with the batch id, the count and the reason, capped at 500 characters.

A log group that read its source and found nothing sends an empty `log.batch`
once it has sent nothing for an hour. A read that could not run sends no batch: it emits `logs` /
`log_read_failed` (`group`, `failure_reason`) when reads start failing and
hourly while they last, then `log_read_recovered`. A `log.batch.ack` naming no
pending batch emits `log_batch_ack_unknown` with a `count`, at most hourly.

The command contract is typed end to end. `command.request` params are JSON
values, not strings: a string is held to its `pattern`, an object or array to
its `schema`, either to `max_bytes` (UTF-8 bytes of a string, canonical JSON
of anything else), and `wire-contract.json` names each param's `type`. A
`command.result` carries the command's own figures under `result`, a shape
declared per command in the contract, never merged into the top level, and a
failure carries `error` (`{code, http_status, upstream_code, message}`) beside
`failure_reason`, which is a closed enum: a reason the set does not know is
refused at construction, and a consumer branches on a name, never a stderr
substring. A `command.sequence` is `steps`, each `{command, params}`, and
every step's result echoes the `sequence_id` and its `step_index`, the three
refusals included.

Every job ends in a known outcome (ADR CORE-017): a result's `outcome` is
`confirmed`, `failed` or `unknown`. A job whose handler never ran gets
`command.cancelled` (`request_id`, `command`, `reason`) instead:
`expired_in_queue` when a Garage job still waits for a slot 20 s after its
signed `ts`, `not_started` when a disconnect drops it before it took one,
`shutdown` when the agent stops first. The agent opens every attempt with a
`command.progress` stage `starting`; a missing one proves nothing, since a
frame can die with its socket. A Garage write (bucket clear and upload
cleanup excepted, both unmeasured on a large bucket) still running past its declared timeout is answered at once with `success=false`,
`failure_reason` `outcome_unknown`, `outcome` `unknown`, and the `object` and
`step` it reached; once its last admin call returns, `command.settled`
(`request_id`, `command`, `object`, `state`) follows, `state` being what
Garage holds (a write's bucket or key read by the id in its params, a create's
key by the name it asked for); null means the agent did not read it, so settle
with a read. `state` is one read, never proof the write finished: a state that
shows the change confirms it, one that does not stays `unknown`, since a call
the agent gave up on can still land. A started Garage job stopped by a shutdown
is `unknown` too; any other group's is `command.cancelled` `shutdown`.
`garage_object_state` reads one bucket or key, by id or key name, and settles
any `unknown`; a name that matches several keys returns them all as ambiguous
candidates.

A disconnect does not stop a started job. Every terminal answer is held in
memory, at most 50 for at most 5 minutes each, and resent on each new session
until a `command.result.ack {"request_id": ...}` names it. Ack only once the
answer's effect is stored, and ack a duplicate without applying it twice. Read
an object only while `register.in_flight` does not list its request; absence
permits the read but does not prove the job never ran. Whatever the list cannot
deliver (a restart, an overflow, an expiry, a lost `command.settled`) is
settled by that read, never resent. A held answer can carry a new key's
secret: it is never written to disk or a log.

Garage S3 access logs name the operation in `s3_op`, keep their existing
`bucket` and `object_key`, and never ship raw URLs or query strings. Garage
also supplies `bucket_id`, empty when it cannot resolve one. Both Garage S3
and Caddy access logs use `peer_ip`.

Caddy access logs describe HTTP method, host and status, with `s3_op` empty:
the generic parser cannot infer storage routing from a URI. Their existing
first-path-segment `bucket` field stays available to egress consumers; correct
attribution on custom domains requires integration-owned serving context.
`log-line-contract.json` declares every parser's fields.
