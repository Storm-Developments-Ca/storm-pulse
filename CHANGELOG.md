# Changelog

All notable changes to Storm Pulse are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Every Garage job ends in a known outcome (ADR CORE-017).** A result now
  says how its job ended in `outcome`: `confirmed`, `failed` or `unknown`.
  A Garage job still queued 20 s after its signed timestamp never runs and is
  answered `command.cancelled` reason `expired_in_queue`. The agent sends
  `starting` itself on every attempt. A Garage write past its timeout (bucket
  clear excepted) is answered `outcome_unknown` with the object and step it
  reached, then `command.settled` with what Garage holds (a lost key create is
  read by the name it asked for). A disconnect no longer cancels a started
  job: a queued one is answered `not_started`, and every terminal answer is
  held in memory (50, 5 minutes) and resent until a `command.result.ack`
  names its `request_id`. `register.in_flight` lists started jobs still
  running. A new read-only command, `garage_object_state`, reads one bucket or
  key, by id or key name. This moves the contract digest: update the control
  plane first, then the agents.

- **The agent reports a node's installed snaps.** A new agent-sent message,
  `inventory.snaps`, carries every installed snap as `{name, version}` from
  `snap list`. It is sent at session start, then whenever the list differs
  (read every 300 s: snaps refresh outside dpkg, with no status file to watch).
  An empty list means snapd answered and holds none. A host without `snap`, a
  snapd that does not answer (a disabled socket) or output not shaped like a
  list sends nothing. This adds a message type, so the contract digest moves:
  update the control plane first, then the agents.

- **A log group can leave a line shape on the node.** `exclude_pattern` is a
  regex on a `[[log_groups]]` entry. A line it matches is not shipped; it stays
  in the node's own log and is counted as `declined` in the agent's own
  `Shipped log.batch` line. It applies after `filter_contains`. Unset, every
  line ships as before. A pattern that
  does not compile is ignored with a warning and the group ships every line: a
  broken filter never hides an error.

### Changed

- **A journald group reads through one `journalctl` kept open.** The agent
  used to start `journalctl` for every batch, and each start can cost seconds
  on a large journal, so a busy unit's stream fell behind. One `journalctl
  --follow` now stays open per group and each read takes a batch from it; what
  is not yet taken waits in the pipe, so memory stays bounded. The checkpoint
  still moves only on an acknowledged batch, and the stream restarts at the
  checkpoint after an unacknowledged batch, an exit or an agent restart. A
  `journalctl` that ends, by exit or by signal, or whose output cannot be read,
  is reported as a failed read before it is started again.

- **`garage investigate health` stops asking whether the Merkle updater is
  meant to be off.** With `disable_merkle_updater = true` the Merkle queue is
  cleared with that reason, and the open question is gone.

- **`garage investigate health` blames maintenance only when it is recent.** A
  maintenance line older than the log's last ten minutes is no longer
  implicated beside pressure read now: an old snapshot is cleared, and an old
  scrub, repair, rebalance or sync start is inconclusive, since it may still be
  running. The evidence names the last line's time as well as the first.

- **A bucket clear slows down when the node does.** `garage_bucket_clear`
  used to resend a failed batch at once and give up after three 30 s socket
  timeouts. After any failure it now waits before the next request, 5 s
  doubling to 60 s, or the server's `Retry-After` capped at 60 s. A batch that
  outlasts the socket read is resent at half its size, down to one key, never
  growing back within a run; a halving or a server-named wait is not an idle
  round, so only failures at one key count toward giving up. Keys from a failed
  batch that a later listing shows gone are counted as deleted, with their
  bytes. A node that fails every delete now takes about 11 minutes to report
  `clear_stalled`, against about 90 s before, on purpose. Failure reasons,
  result fields and progress messages are unchanged.

- **A bucket clear runs for up to twelve hours before giving up (was thirty
  minutes).** A server that paces deletes can hold a large clear well past
  thirty minutes, and the old backstop ended it part way. The give-up result
  is unchanged in shape: `clear_stalled`, now reading `clear exceeded 43200s`.
  The job still holds the caller's credential in memory for its duration, so
  that window grows with it.

- **A log batch counts declined lines apart from dropped ones.** `dropped` used
  to count every line a parser returned nothing for, so a quiet Garage node
  logged `lines=0 dropped=20` while healthy: the lines were its own read-only
  admin polls and requests naming no key, left out by rule. Those are now
  `declined`, and `dropped` counts only lines the parser could not read. The
  journal line reads `lines=N declined=N dropped=N duration_ms=N`, and
  `stormpulse investigate logs-pipeline` clears a group whose lines were all
  declined without sampling its source. On the wire, `log.batch` keeps its
  shape and `dropped` carries the narrower count; `declined` is not sent, so
  the contract digest does not move.

### Added

- **`stormpulse garage writes --deletes` prints the delete rate and what it
  costs.** `del/m` is delete requests answered a minute, `gc/m` and `rs/m` are
  how fast the GC todo and resync queue grow, and `gc/del` is GC todo growth per
  delete request, which rises with the number of blocks each deleted object was
  stored as. `MB/s`, `mdms`, IO pressure and the queue lengths print beside
  them. Not with `--storage`. Nothing new goes on the wire.

- **`garage investigate health` judges delete load.** It counts Garage's delete
  request lines over the log's last ten minutes, so it still reads while
  Garage's own metrics time out; Garage's delete counter stands in when the log
  cannot be read. Ten delete requests a minute or more are implicated only
  beside implicated IO pressure. The detail shows what the GC todo and resync
  queue did over the reading gap.

- **Garage sends a writes reading every five minutes, and the v1 digest moves.** `GarageState` gains one field, `writes`: the latest reading, with S3 write rates and latency, bytes written, block and metadata write latency, the Merkle, insert, GC and resync queue lengths, IO pressure, and the data and metadata storage by device or pool name. It names up to 8 of the workers Garage reports busy, and each storage carries its writes, reads and bytes read a second; `stormpulse garage writes --storage` prints those as a table. Rates are against the previous reading, over the real time between them. It is `null` until a reading succeeds. On ZFS the reading runs `zpool iostat` from `[garage] zpool_binary`, a new optional key that must be an absolute path and defaults to `/usr/sbin/zpool`. A sampler takes it on its own thread, so state collection and `garage_refresh` never wait for it. The agent sends numbers, never a verdict (CORE-016). A new `GarageState` field moves both the v1 `digest` and `contract_digest`: update the control plane first, then the agents.

- **The agent reports a node's installed packages, and again whenever dpkg
  changes.** A new agent-sent message, `inventory.packages`, carries the node's
  release codename and every installed dpkg package folded to its source package
  at the source version, one entry per (source, version). It is sent at session
  start, then only when `/var/lib/dpkg/status` moves (checked every 300 s), never
  per heartbeat. A list is the node's whole truth, so a partial one is never sent:
  a package mid-upgrade, an error flag, or a host with no `dpkg-query` or no
  `VERSION_CODENAME` sends nothing. The register OS block also carries `codename`.
  This adds a message type, so the contract digest moves: update the control plane
  first, then the agents.
- **A state read that fails says so on the wire.** When an Integration's periodic
  collect raises, the agent emits one `integrations` / `collect_failed` event
  carrying the Integration's id and the exception's class name. The exception's
  text stays in the host's journal. This adds an event source, so the contract
  digest moves with the entry above.
- **The agent reports ZFS pool health.** A new built-in Integration, `zfs`,
  enabled by a `[zfs]` table, runs `zpool status` every 300 s and emits one
  `zfs` / `pool_reading` event per pool: state, data errors, summed read, write
  and checksum counts, scan function and state, and up to 16 bad devices. The
  state blob carries every pool with its data, log and spare devices. The new
  `zfs_refresh` command reads on demand and restarts the 300 s clock. It never
  changes a pool and needs OpenZFS 2.3 or newer (ADR CORE-013). This adds an
  Integration, an event source and a command, so both the integrations digest
  and the contract digest move: update the control plane first, then the agents.
- **A log group says whether its source was quiet or could not be read.** A
  group whose read runs and finds nothing, and that has sent no batch for an
  hour, sends an empty `log.batch` (a quiet batch). A read that cannot run sends
  no batch: it emits `logs` / `log_read_failed` with the group and a reason from
  a closed list (`source_missing`, `tool_missing`, `tool_failed`,
  `read_timed_out`, `read_error`) when reads start failing and at most hourly
  while they last, then one `log_read_recovered` once reads have run a clean
  minute (ADR CORE-015). A
  `log.batch.ack` naming no pending batch now also emits
  `log_batch_ack_unknown` with a count, at most hourly. These are new event
  kinds, so the contract digest moves with the entries above.

### Changed

- **An Integration declares its own state shape.** The contract gains an optional
  `wire_shape`, required with `collect_state`, and the wire contract reads every
  shape from the registry. Garage's shape and the v1 digest are byte-identical.

### Fixed

- **A filtered backlog drains at once.** A read whose lines all missed the
  group's filter and filled its cap waited the full ship interval before the
  next read, so a group drained one batch of filtered lines an interval. Once
  that range is checkpointed, the next read now starts at once.

- **Presigned S3 requests reach the access log.** Garage writes `(key ...)` on a
  request line only when the key came in the `Authorization` header, so a
  presigned request's line names no key and the `garage_s3` parser dropped it
  (Deuxfleurs/garage#1603). The parser now takes the key id from the line's
  `X-Amz-Credential` query parameter when Garage logged none. A line naming no
  key either way is still dropped, and the query string is still never shipped.

- **A journald log group drains a burst instead of falling hours behind.**
  Each read ran `journalctl --after-cursor` to the end of the backlog and kept
  200 lines, so a read grew with the backlog (about 7 s each on a node an hour
  behind) and the group shipped one batch per 10 s interval whatever was
  waiting. The reader now stops at the batch and ends the child, a full batch
  is followed by the next read as soon as its ACK lands, and a group with a
  batch in flight reads nothing until that ACK (a tick inside the window used
  to ship the same range twice). The Checkpoint still moves only on ACK.

### Changed

- **`stormpulse` with no command prints argparse's own help.** The hand-written
  list named 13 of 16 commands (`logs`, `rclone` and `integration` were missing).
  Every command now registers itself through one `add_<name>_subparser` and
  binds its handler with `set_defaults(func=...)`, so the list is generated from
  what is registered and a test fails if it is not. A group with no subcommand
  (`config`, `garage`, `caddy`, `rclone`, `logging`, `signoff`) prints its own
  help the same way. Flags, defaults and exit codes are unchanged.

## [0.9.0] - 2026-10-30

**Never root.** 0.9.0 removes the system install mode. There is one way to
install and run Storm Pulse, as the sudo-less user that owns rootless Docker,
and every `stormpulse` command refuses UID 0 before it reads an argument.
Root work is not Storm Pulse's purpose. A box that needs it pairs Pulse with
Ansible or another tool built for root, and that pairing is the operator's.

### Removed

- **System mode and `migrate-to-rootless`.** There is one install: rootless,
  as the sudo-less operator user that owns rootless Docker, with config under
  `~/.config/stormpulse/`, data under `~/.local/share/stormpulse/` and a
  systemd user unit. `/etc/stormpulse`, `/opt/stormpulse`, the `stormpulse`
  system user and the system unit are no longer written or read.
- **`init --system` and `init --user`.**
- `InitContext.mode` stays in the SDK and is always `"user"`. `SDK_API` is
  unchanged.

Still on a system install? Run `stormpulse migrate-to-rootless` from 0.8.x
before upgrading.

### Security

- **Every command refuses root.** `stormpulse` checks the effective uid before
  it parses an argument and exits with "Storm Pulse will not run as root: run
  as the user that owns rootless Docker, not with sudo." Run as root, any
  command could leave files the rootless agent cannot read, such as a renewed
  key or an edited config. A hand-written root unit now fails at start.
- **`init` writes the config where every other command reads it.** It wrote
  `~/.config/stormpulse/` and ignored `XDG_CONFIG_HOME`, while `signoff seal`,
  `signoff unseal` and the other commands read `$XDG_CONFIG_HOME/stormpulse/`.
  With `XDG_CONFIG_HOME` set, the reseal command could not find the config.
  Every config path now comes from one resolver.

- **A lost seal file no longer opens the hatch.** The agent read a missing
  `signoff.sealed` as unsealed, so a migration to a fresh data directory, a
  wiped state directory, or
  `stormpulse run` without `init` started an agent whose dashboard could
  dispatch `run_verify_block` and `run_apply_block` without the operator ever
  unsealing. The hatch is now open only while `signoff.unsealed_at` exists, and
  only `stormpulse signoff unseal` writes it. `signoff.sealed` is still written,
  so a downgraded agent stays sealed. An agent unsealed before 0.2.0 that never
  recorded an unseal time reads as sealed after this update; unseal it again
  if you meant it open. CORE-004 decisions 2 and 6 are amended.

### Changed

- **CI runs on the public `python:3.12-bookworm` image.** The Tests workflow
  used a Storm-private registry image, so nobody outside Storm could run the
  pipeline the badge reports. Every job now runs on the official image, the
  checkout needs no token, and `make test-ci` reproduces the run with no
  registry login. Fitness Function 12 now checks that every job in the Tests
  workflow names one image. The weekly dependency report keeps its own image.

## [0.8.2] - 2026-10-26

Security fixes for the sign-off seal and the external integration grant, and
the two log-shipping gaps 0.8.1 left open. **This release changes the wire:** a
new event moves `contract_digest`, so the control plane vendors this release's
`wire-contract.json` in the same window as the agent update. Until both digests
match, commands pause on that node; metrics, logs and events keep flowing. The
v1 `digest`, the `commands` section and `SDK_API` 3 are as in 0.8.1.

### Security

- **A reseal during a sequence stops its later verify and apply steps.** The
  seal was checked once for the whole batch, so a sequence admitted while
  unsealed kept running its hatch steps after the operator resealed. Every step
  now meets the same admission gate as a single command (seal, then fence,
  then pending restart) right before it runs. A refused step sends its
  `signoff_sealed`, `forbidden` or `restart_required` result with the
  `sequence_id` and `step_index`, and the sequence ends there, even with
  `stop_on_failure` false. Effects of steps that already ran are not undone.
- **Revoking an external integration's grant takes effect on a running agent.**
  The grant read at boot used to keep authorizing an adapter's commands, queued
  jobs and callbacks after a revoke on disk. Every execution boundary now reads
  the current grant: dispatch in every mode, the whitelist for subprocess
  commands and each sequence step, and each job attempt. Revoking
  `command_contributor` fences the commands and keeps observation; revoking
  `integration_load` fences both, and before a cold start imports nothing. A
  grant that cannot be read authorizes nothing.

### Added

- **`signoff/sealed_refusal` event.** Every sealed refusal, single command,
  whole sequence or mid-sequence step, leaves one event with the command name,
  status and refusal text, keyed by `command_ref` to the envelope the control
  plane sent. Params are never included. This is the event that moves
  `contract_digest`.
- Fitness Function 19: every external adapter seam answers to the current
  grant. A probe adapter whose every callable is a tripwire fails the check when
  any seam reaches adapter code after a revoke.
- Fitness Function 20: every hatch execution rechecks the seal. A throwaway
  agent booted unsealed fails the check when a verify or apply block reaches
  the shell after an earlier sequence step reseals, or after a reseal before a
  single request.

### Fixed

- **The streaming Docker tailer no longer skips lines when ACKs arrive out of
  order.** The checkpoint commits only the acknowledged prefix: out-of-order
  ACKs land in order, a lost batch is read again before a later ACK moves past
  it, and a late ACK from before a rewind is refused.
- **A `copytruncate` that regrows past the ACKed offset is detected.** Each
  checkpoint stores the head of the file it read (length and digest), so a file
  truncated and rewritten past the old offset ships from its start. A
  checkpoint an older agent wrote keeps its offset, so the upgrade re-ships
  nothing; a rotation or truncation across the upgrade is still caught by inode
  and size.
- **A directory at a spool segment name is left where it stands.** It used to
  be renamed aside and could not be linked back, so later segments at that name
  shipped once and were never deleted.

### Changed

- **A fenced step mid-sequence raises `commands/whitelist_rejection` and ends
  the sequence.** It used to fail quietly, and with `stop_on_failure` false the
  sequence went on.
- The log ACK line reads `Confirmed batch <id> for group <group> (range ends
  <offset>)`. It used to say the position advanced, even when the checkpoint
  held.

## [0.8.1] - 2026-10-25

Stability fixes for log shipping, the integration event spool, job retries and
reconnect. Nothing on the wire changes: `wire-contract.json`, its digests and
`SDK_API` 3 are as in 0.8.0, so the control plane needs no refresh.

### Fixed

- **A log filter that excludes a whole read no longer stalls the file.** The
  excluded lines are consumed, so matching lines after them ship; they used to
  wait forever behind the first all-excluded batch.
- **A late log ACK moves only the checkpoint it was read for.** Each batch
  carries the file generation and range it came from, so an ACK for a file that
  has since been rotated or truncated no longer stores its offset against the
  new file and skips its lines. An ACK for another group, a duplicate, or one
  that arrives out of order is refused and moves nothing. Docker timestamps no
  longer rewind on a late ACK.
- **Settling an integration's spool segment deletes only the file that was
  read.** A segment written again at the same name, or renamed over a refused
  symlink, is kept and shipped; it used to be deleted unread.
- **A job retry never starts after its `retry_window_s` has closed.** A retry
  that overslept its park or waited for a permit past the window now ends with
  the last real outcome and `retries_exhausted`. `attempts` counts handler runs.
- **Reconnect resends unacknowledged event batches oldest first.** They came
  back in reverse batch order; overflow now drops the oldest of the rebuilt
  stream and counts it in `dropped_events`.

Still open, for 0.8.2: the streaming Docker tailer can skip lines when ACKs
arrive out of order, and a `copytruncate` that regrows past the ACKed offset is
not detected.

## [0.8.0] - 2026-10-24

Integrations get their own event spool, a job can ask to run again, and
metrics report every real mount.

**Refresh the control plane's vendored `wire-contract.json` before your
agents.** Its `contract_digest` changes; a control plane that checks the digest
sees an unknown one from every upgraded agent until it does. `SDK_API` is now
3 (it was 2): an integration that uses the event spool or declares
`retry_window_s` should declare `sdk_api = 3`, so an older agent refuses it by
version instead of failing to load it.

### Added

- **Integrations feed their own events.** An integration declares an event
  source and a spool directory; its emitter, in any language, writes JSON-lines
  segments that the agent ships on `events.batch` and deletes after the ack.
  `wire-contract.json` (schema 5) publishes the segment format under
  `integration_events`. SDK API 3.
- **Metrics report every real mount.** `disks` lists each mounted ext4, xfs,
  btrfs, zfs or f2fs filesystem once per device, `/boot*` skipped, with its
  `device`, `mount`, `fstype`, `used_bytes` and `total_bytes`. ZFS datasets of
  one pool each count the pool's free bytes in `total_bytes`; group them by the
  pool in `device` before summing. The `disk_*` fields still describe `/`.
- **A job may ask to run again.** A job command declares `retry_window_s`
  (1 to 600 seconds). A failed outcome carrying `retry_after_s` is parked
  without its permit and re-run with the same params and `command_ref`. The
  control plane still gets one `command.result`, now with `attempts` and
  `retries_exhausted`. `contract_digest` moves; a command with no window keeps
  its `command_specs_digest` (ADR CORE-012).

### Changed

- **An undeclared event field refuses the whole event.** It was stripped and the
  event forwarded; now the event is dropped and counted in
  `dropped_events.undeclared`, which counts events, not fields.

- **`integration doctor` fails where it used to pass.** It loads sealed external
  adapters exactly as boot does, and exits 4 when a ready integration reports a
  capability that is not live, or when asked about an id the agent has not
  registered (that printed nothing and exited 0). An error in a package the
  active pointer has moved past is now a warning: nothing loads it, but a
  rollback to it would fail.

### Fixed

- `stormpulse update --version 0.6.0` installs release tag `v0.6.0` from git; it
  exited 2 unless `--source pip`. This is the per-node rollback. `--branch` with
  `--version` is refused.
- A bucket Garage answers a definite 404 for leaves the cache at once, so its
  usage stops being reported; it used to wait for the next full diff.

### Security

- Development dependency floors past their advisories (`certifi`,
  `virtualenv` GHSA-cx6f-vjhg-g3cc, and the development lock past `urllib3`).
  Nothing shipped to a node changes.

## [0.7.0] - 2026-10-10

Protocol v2 strengthens Storm Pulse's messaging contract: signed commands,
structured results, and explicit version negotiation. Integrations use that
contract to report their own state and run their own commands.

**Upgrade the control plane before your agents.** This release requires protocol
v2 support and the updated `wire-contract.json`. Agents will refuse to connect to
a control plane that only speaks v1.

### Added

- **Garage reports data freshness.** The Garage integration reports bucket read
  times and incomplete reads, so the control plane can distinguish a bucket it
  failed to read from one that was deleted. Protocol v2 carries generic state
  metadata supplied by integrations; Garage owns the bucket-specific details.
- **See what's running on a server.** Agents report the server's boot ID, agent
  start time, and component versions, including Garage. Integrations also report
  why their commands are blocked, making missing commands easier to diagnose.
- **Get useful command results.** Jobs return structured results and errors,
  giving the control plane consistent failure codes and command-specific figures
  such as deleted object counts. Invalid parameters are rejected before work
  starts.
- **Run sequences with parameters.** Each step can now have its own inputs, and
  results identify the step they belong to. On graceful shutdown, the agent
  reports which running jobs it cancelled.
- **Refresh Garage with fewer admin calls.** Optional `[garage] hint_file`
  support lets a local process flag buckets for refresh. With hints enabled,
  bucket membership is checked every minute and all buckets are re-read every
  five minutes. Without hints, each state push still reads every bucket.
- **SDK v2 component reporting.** Integration authors can report component
  versions through an optional hook. Existing SDK v1 integrations still load.

### Changed

- **Incompatible connections pause commands and explain how to recover.**
  Matching catalog digests are required before requests or sequences run;
  monitoring remains connected. Locally installed adapters no longer alter
  the release catalog or prevent registration.
- **Jobs stay owned until their follow-up work ends.** Shutdown now waits for
  result sending and state refresh, and reconnects cannot publish an old job's
  refresh through the new connection. Cancellation no longer contradicts an
  already attempted result; queue counts include ongoing cleanup.
- **Integration failures come with a recovery step.** A failing configuration,
  enablement or host check disables that integration while the agent and its
  siblings continue. Config checks and doctor report the same safe diagnostics
  and point to the next command to run.
- **Caddy logs describe HTTP traffic.** Requests to normal websites no longer
  get guessed S3 operation names. URLs remain redacted, and the existing
  `bucket` field is retained for egress accounting.
- **Malformed commands fail clearly.** Command fields and sequence controls
  are checked before execution. Invalid signatures remain authentication
  refusals; malformed signed payloads receive an error response.
- **State acknowledgements identify their snapshot.** `metrics.ack` requires
  `push_id`. Late acknowledgements cannot clear newer integration reads, even
  when the same resource was read again.
- **Stronger command signing.** Signatures now protect the entire message,
  including its destination, ID and parameters. Unsupported or malformed
  messages get an explicit error response.
- **More useful, quieter logs.** S3 access logs name the operation, such as
  `GetObject` or `PutObject`, instead of shipping request paths and query strings
  that can contain signed URL credentials. Garage reads produce one summary
  event; failed admin calls still get individual events. Daily certificate
  checks show expiry and when renewal becomes due.
- **More predictable events.** Events have sequence numbers and checked fields.
  Rejected batches are reported and dropped instead of repeatedly resent.

### Removed

- Protocol v1 and its command signing format. Control-plane command senders must
  use v2 signing; `wire-contract.json` includes examples to verify against.
- The old command result and sequence layouts: command-specific output now lives
  under `result`, errors under `error`, and sequences use `steps` instead of
  `commands`. Job event parameters now live under `attrs.params`.
- `path` and `client_ip` from Garage S3 and Caddy access logs. Log consumers should
  use `peer_ip` on both and `s3_op` on Garage S3 logs; Caddy leaves `s3_op` empty.
  Garage object keys are still included.
- The two-second new-bucket detector and `detector_interval_seconds` setting.
  New buckets are discovered on the next full read, or the next minute's
  membership check when hints are enabled.

### Fixed

- `garage_get_key_buckets` reads Garage 2.4 and 2.3 alike. Garage 2.4 lists a
  detached bucket with every permission false; that is no grant, so it is skipped.

### Security

- Raised the minimum `cryptography` version from 48.0.0 to 50.0.2 to exclude
  versions affected by known security advisories.

## [0.6.0] - 2026-10-05

### Added

- Fitness Function 14: no publisher signing key in the agent. `stormpulse/`
  importing `authoring` or naming an Ed25519 private key fails the check. It
  replaces a test that grepped for one function name and so also flagged the
  agent's own mTLS key, which cert renewal loads.
- `make test-ci` runs the test job the way CI does: the CI image, as root, on
  a read-only copy of the tree. It needs Docker, so `make check` leaves it out.

- The agent renews its own client cert (ADR CORE-010, decisions 1 to 5).
  Once a day, inside 30 days of `notAfter`, it writes a fresh pending key
  (`agent-key.pem.new`, 0600) before sending anything, then POSTs a CSR to
  `https://<pulse host>/api/renew/` over mTLS, presenting the current cert.
  On success the old pair moves to `.prev`, the new pair goes live, and the
  SSL context is rebuilt in memory; the open socket is left alone, so the next
  reconnect presents the new cert. The loop lives beside the connection, not
  inside it: a flapping link adds no attempts. Each attempt emits
  `cert_renew_succeeded` or `cert_renew_failed` with `days_remaining` and a
  `reason` (`creds_not_writable`, `unreachable`, `endpoint_missing`,
  `refused`, `http_error`, `bad_response`, `cert_unreadable`, `unspecified`),
  never key or cert material, and logs a journal line, at ERROR inside 14
  days. A response is installed only if it certifies the pending key, chains
  to `ca.pem`, is valid now and names the agent id. The renew
  endpoint belongs to the control plane and is not live yet, so until it is a
  404 is an ordinary daily failure and that failure is the expiry warning.
  User mode only: a creds directory the agent cannot write, or a run as root
  (system mode, `sudo stormpulse renew`), fails up front with
  `creds_not_writable`.
- Boot falls back to `agent.pem.prev` / `agent-key.pem.prev` when the live
  pair will not load, and logs at ERROR naming both. With both broken it
  raises the same error it raised before. A swap cut off after the new cert
  went live is finished from the pending key before the load. The daily check
  judges the cert the context actually holds: an agent on `.prev` renews at
  once, whatever the live file says, and warns by `.prev`'s expiry.
- `stormpulse renew [config]` runs one renewal by hand, ignoring the 30-day
  window, and prints days remaining before and after. It writes files only;
  a running agent sees the new serial at its next daily check and rebuilds
  its context.
- `stormpulse investigate box` adds a "client cert expiry" suspect:
  IMPLICATED under 14 days or when the agent would present `.prev`, CLEARED
  otherwise, INCONCLUSIVE when the cert or config cannot be read.

- Fitness Function 13: every shell hatch ships sealed. A registered command
  whose argv runs `sh -c` (or bash, dash, zsh) and is missing from
  `SEALED_COMMANDS` fails the check, as does a sealed name with no command.
  The hatch names now live once, in `stormpulse.commands.registry`.

- Fitness Function 12: CI runs what `make check` runs. A `make check` target
  with no CI caller, a scan tool run directly from the workflow, a job off the
  `docker` runner, or disagreeing CI image tags fails the check.

- Fitness Function 11: docs and comments stand on their own. A line that
  points at another repository instead of describing the behaviour fails the
  check; the glossary term for the far end of the wire is the control plane.

- `wire-contract.json` now declares the command surface: a `commands`
  section lists every command the registry can build (the sealed sign-off
  hatches included, `disabled_commands` ignored) with each param's
  validator (`pattern`, `max_bytes`, `schema`, `secret`, and a `default` when
  one is set and not secret). A dispatcher can pin what it sends against what the
  agent accepts. The section sits outside the digest, so no deployed agent's
  advertised digest moves; the artifact's `schema` is 2 because the
  envelope gained a top-level key. Fitness Function 9 holds the section to
  the registry: a missing, extra, or drifted param fails the suite.
- A `schema` validator for JSON-valued command params. Alongside `pattern`
  and `max_bytes`, a param can declare its decoded shape (object keys and
  which are required, map entries with a key pattern, list items and a
  cap, string patterns and byte caps, integer bounds, booleans, nullable),
  and the agent checks it at dispatch after the byte cap, before any handler
  runs. Violations name the JSON path and the rule, never the value, and a
  secret's detail is withheld. `buckets_custom_domain_caddy_sync.tenants`
  and `garage_converge_account_key_rotation.bucket_snapshot`, both
  size-checked only until now, declare schemas. SDK adapters declare
  `SdkParamDef.schema` the same way; it is published in `wire-contract.json`
  and stays outside `command_specs_digest`, so no sealed grant moves.
- Per-bucket CORS rules via the admin API: `garage_bucket_cors_get` returns
  a bucket's rules in Garage's own JSON shape (the S3 XML names: `ID`,
  `MaxAgeSeconds`, `AllowedOrigin`, `AllowedMethod`, `AllowedHeader`,
  `ExposeHeader`), and `garage_bucket_cors_set` replaces them through
  `UpdateBucket` as a compare-and-swap: the caller sends the rules it loaded
  as `expected_rules`, and when the live rules differ the write is refused
  with `cors_rules_stale` and the current rules, so nothing is written over
  a change the caller has not seen. An empty `rules` list clears the
  config. Both params are `schema`-checked to exactly those keys. Neither
  command takes an S3 credential: the node's admin token does the work.

### Removed

- `stormpulse.commands.run_deploy_sequence`. Nothing called it; the agent
  runs `command.sequence` through its dispatcher alone.

### Fixed

- A signed command can no longer be replayed after its nonce is evicted.
  Commands dated up to 5s ahead stay fresh for `command_max_age_seconds`
  plus 5s, but nonces were kept only `command_max_age_seconds`, leaving a
  window of up to 5s where a captured command verified twice. Nonces now
  outlive the freshness window.
- A `command.sequence` naming a job or refresh command is refused before
  any step runs. The sequence path ran every step as a subprocess, so a job
  command's bare name went to a PATH lookup instead of an absolute binary.
  The refusal is a `validation_failed` result on the wire.
- A command param whose value contains `&<another param of that command>=`
  is refused. Params are signed as `k=v&k=v`, so such a value signed the
  same as a different param set, and the signature could not tell them
  apart. Other uses of `&` in a value are unaffected.

- The push-time dependency scan reads the installed tree. Skylos `--sca`
  sees exact pins only, and the manifest's ranges left it scanning 1 package;
  `make security` now freezes the environment to pins first (93 packages).

- `garage_delete_provisioned_bucket` no longer deletes access keys. It
  deleted every key the bucket delete left attached to no bucket, which
  included account-level keys that are meant to outlive their buckets: a
  customer deleting their last bucket lost the key their tooling used. The
  agent cannot tell a bucket's own key from an account key, so key deletion
  belongs to the control plane, which names the keys it owns. The result no
  longer carries `keys_deleted` or `keys_skipped`, and `step_completed` is
  `bucket_delete`.
- `load_hmac_secret` no longer strips a raw 32-byte key. Enrolment writes
  raw HKDF output, and when its first or last byte was an ASCII whitespace
  value (about one agent id in twenty) the agent verified with a 31-byte
  key: registration succeeded, every dispatch failed
  `HMAC verification failed`, and re-enrolling could not help because the
  key is derived from the agent id. Text-form secrets are still stripped.

## [0.5.1] - 2026-09-19

### Changed

- `garage_bucket_clear` now runs for up to thirty minutes before giving up
  (was ten). The backstop exists because the job holds the caller's
  credential in memory for its duration; a larger bucket needs the longer
  window, and the give-up result (`clear_stalled`) is unchanged in shape.

## [0.5.0] - 2026-09-16

### Added

- **An Integration contributes its deploy subject, and the node still overrides it** (ADR CORE-009 decision 10). A node running an Integration should not be hand-told a fact it already knows about itself: enabling the integration yields its subject with nothing typed. The descriptor supplies a default and the node's own `[investigate.deploy.<subject>]` table overrides it field by field, including `enabled = false` to switch one off. Contributed subjects are deliberately NOT authoritative: an authoritative one would let a package update widen a search root on every node carrying that integration with no local brake. The subject still resolves from something installed on the box, never from the wire. New public SDK type `SdkDeploySubject`; no allow rule binds to a subject, so `command_specs_digest` does not move and no release order is forced.

- **`stormpulse investigate deploy --init` derives a subject from a unit file** (ADR CORE-009 decision 11), for boxes with no Integration. It offers the box's operator-installed units and reads `WorkingDirectory`, `ExecStart` and `FragmentPath` to propose the expected root, search roots and subject name; you confirm or edit. A unit file *is* the declaration of where its thing lives, which is what makes an out-of-root binary a finding by the node's own account rather than against a path someone remembered. Derivation refuses rather than guesses: a unit naming no `WorkingDirectory` and no absolute `ExecStart` yields no subject, and `/` is never an expected root, because an invented root gives a probe that reports cleanly about a place nothing was installed and on screen that is indistinguishable from health. The investigation itself stays one-shot and non-interactive; authoring config is a separate act.

- **`stormpulse investigate deploy`: a core investigation that answers whether a thing is actually deployed on this node** (ADR CORE-009). Every other investigation explains a system that is running; this one reports absence, which is the single fact a node structurally cannot volunteer - a box with no guard has no guard to speak, and residue in a directory nobody expected has nothing that reports it. Generic over any node (Main Site, Forgejo, Garage, Buckets, runners), not guard-specific, because the question is loudest exactly where the thing is not installed, which is the box that could not host an Integration to declare the check. Per subject it reports: unit presence and active state in BOTH the system and user managers (a system-only check on a rootless box reports "no unit" for a unit that is running, which is a false CLEARED), a process check matching the program name with the probe's own pid, process group and ancestry excluded, listeners on the declared ports, and a bounded artifact walk. A binary inside a search root but outside the expected root is reported as a finding, not an error: that is the 2026-09-07 shape where every install site in the repo named `/home/storm/guard` and the alpha disk held `/home/storm/buckets-guard`.

- **`[investigate.deploy.<subject>]` config section.** Units, expected root, search roots, ports, depth and byte caps resolve from the node's own TOML and from nowhere else: no path, glob or unit name can arrive over the wire, so the control plane cannot point a node at a file of its choosing. The walk never leaves the declared roots, never follows a symlink, and never descends past `max_depth` (1-8, default 3); it reports a file's existence, size and mtime and never opens it. The bound has a real cost and the case file states it: residue in a root nobody declared is not found, and the verdict is INCONCLUSIVE naming the one-off `find` that would settle it, rather than the probe widening itself. An invalid subject is skipped with a warning rather than aborting boot (the `[[log_groups]]` precedent), and a node with no section reports INCONCLUSIVE, never CLEARED.

### Changed

- **A node may expose the deploy investigation over a road it bounds itself** (ADR CORE-009 decision 12). An operator may place a dedicated key in a node's `authorized_keys` behind `command=`, pointing at a runner that accepts only `investigate`. The bound lives on the node, not in the caller: an allowlist in a caller is a promise the caller makes about itself, and a bypassed or buggy caller keeps whatever access its key has, while a forced command is enforced by the subject and revoked by deleting one line. The runner accepts what the installed CLI has rather than a list it carries, so a new investigation is reachable as soon as the agent carrying it is installed, with no runner change. No caller-supplied window, pattern or config path, and no run-everything mode. This amends the first half of CORE-009's original refusal of an SSH probe; the second half stands, because that road runs the existing instrument rather than building a second one.

### Fixed

- **The golden log fixtures published in every wheel now carry synthetic values.** `wire_shape.py` and the Garage test fixtures stated a policy of using real captured output, and the captured lines carried a real client IP, a real Garage access key id and a real bucket alias. The SHAPE is still taken from real output, because an invented shape can pass a parser while missing the branch a real line takes; every VALUE is now a documentation address (RFC 5737), an obviously-fake key id and a placeholder bucket. A golden fixture ships to everyone who installs the package, so a captured value in one is a disclosure, not a test detail.

## [0.4.2] - 2026-08-22

### Added

- **Log groups can tail a systemd unit's journal** (`source_type = "journald"`, `unit = "example.service"`, `parser = "journald"`). Until now a host-native service could only be shipped by pointing the agent at a file the service wrote itself, which works for something like Caddy that emits timestamped JSON, and does not for a service that writes plain lines to stdout: `docker_raw` requires a leading RFC3339 timestamp and drops everything else. Tailing the journal instead means the service needs no `StandardOutput=` redirect, no log directory, no permissions on it and no rotation policy, and the journal supplies the timestamp the line itself lacks. Position is the journal's own cursor, so there is no byte offset to keep in sync and no rotation to detect. A first run seeds from the newest record rather than replaying the unit's whole retained journal, and a backlog larger than `max_lines_per_batch` drains oldest-first across intervals rather than being skipped. A missing `journalctl`, an unknown unit, a timeout or a non-zero exit all collapse to an empty batch and leave the stored cursor where it was.

- **`stormpulse logging init` can add a journald group.** Opt-in with a NO default, so a Docker-only box answers one question and moves on. The wizard detects the box's operator-installed units and offers them by number, filtering out distro units, un-instantiated templates, the agent itself and units already configured; free text still takes anything detection did not surface, so the list is an offer and never a cage. Both routes then run the check a hand edit cannot make: the unit's journal is read before the block is written, so a typo is caught at setup instead of becoming a group that ships nothing forever. Detection proves a unit exists, never that this user can read it, which is a different question on a box where the agent is not in `systemd-journal`. An unreadable unit is reported and can still be added deliberately, because a freshly installed service and a typo look identical from here. The group name is derived from the unit with anything the config loader would reject replaced, since a name the loader refuses produces a block skipped at load that looks exactly like a configured group.

### Changed

- **The changed-line quality gate now runs on pushes to main, not only pull requests.** This repo's normal flow is direct-to-main commits, so a PR-only gate never fired. A push diffs against the push event's own before-SHA (every commit in the push; falls back to the last commit when the before-SHA is unusable, e.g. a force push), a pull request still diffs against origin/main. A push whose diff is empty skips loudly instead of letting Skylos's empty-changed-set fallback run a full scan that is red on the legacy baseline.

## [0.4.1] - 2026-08-19

### Changed

- **ListObjectsV2 response parsing refactored** (`_parse_list_response` reads child fields through one `_sub_texts` helper instead of three hand-rolled scans). Behavior identical; the full suite pins it.

### Fixed

- **`make pre-release-check` now refuses a dirty working tree.** 0.4.0 was built from a checkout carrying an uncommitted modification, so the published wheel matched no commit; it is yanked on PyPI and was never deployed to any node. The check now fails unless `git status --porcelain` is empty, making an unauditable artifact structurally impossible rather than a thing to remember.

## [0.4.0] - 2026-08-19 [YANKED]

### Added

- **The agent declares the wire shape it emits and advertises its digest.** `wire-contract.json` at the repo root is the generated, committed declaration of every message type and field the agent sends (`make wire-contract` regenerates it; a fitness function fails the build when the code and the declaration drift). On register, the agent sends `wire_contract`, a digest of that declared shape. Dashboards that vendor the contract can compare digests and treat an unrecognised one as a stale vendored copy rather than guessing; the field is additive, so older dashboards ignore it unchanged. This is the emitter half of the drift gate: it detects that the two sides are reading different specs, not that either is correct.

- **A diff-scoped quality gate now runs on pull requests and in `make check`** (`make quality`, Skylos). It scans only the lines a change touches relative to `origin/main`, so new code meets the complexity/nesting/cohesion bar while the tree's existing findings remain a known baseline to burn down deliberately. SKY-L009 (print/debug leftover) is globally ignored with its reason in `[tool.skylos]`: Case files, wizard prompts, and init steps are Pulse's human-first output surface, and the rule has no per-path scoping.

- **A security, secrets, dependency-CVE, and AI-defect gate now runs in CI and `make check`** (`make security`, Skylos). The exit code comes from a zero-tolerance `[tool.skylos.gate]` policy in pyproject.toml (no criticals, no highs, no secrets, no AI defects). Path-taint families (SKY-D215/D324/D325) are excluded with their reason documented in `[tool.skylos]`: Pulse's job is reading and writing operator-owned files, so an "attacker-controlled path" is the agent's normal input. Three false-positive CRITICALs carry inline reasoned ignores (an `ALTER TABLE` built from a hardcoded list, and two "SSRF"s that are the agent contacting its operator-configured endpoints). The config template's `hmac_secret` line moved out of the template string so the path-not-a-secret suppression lives in code, with byte-identical generated output.

- **A dead-code gate now runs in CI and `make check`** (`make deadcode`, Skylos 4.33.2, pinned in the dev extra). Scoped to unused functions, imports, variables, classes, and files (SKY-U001..U005); unused parameters (SKY-U006) stay out because callback signatures are interface conformance, not dead code. The tree starts clean: four dead symbols removed, one unused unpack renamed, and two deliberate contract declarations (`AuthError.REASONS`, `LongRunningFactory`) carry inline `# skylos: ignore` comments with their reasons.

- **Enrollment now carries the dashboard's explicit WebSocket transport URL.** New dashboards can keep ordinary-HTTPS enrollment on one hostname and return a separate mTLS-only `dashboard_url`; `stormpulse enroll` stores it in `enroll.json`, and `stormpulse init` prefers it as the generated config default. Older dashboards remain compatible: when the response omits the additive field, init retains the historical same-host derivation.

- **The file-browser walk is proven against a real Garage at scale** (`tests/wire/garage/test_walk_bucket_stats.py`, 11 tests). `walk_bucket_stats` backs every folder click in the dashboard's file browser, and its two hardest properties are invisible to a fake. **Pagination past 1000 objects**: ListObjectsV2 caps a page at 1000, so every real customer bucket is multi-page, and page two rides Garage's own continuation token back as a signed query parameter. The token this cluster returns literally begins with `]` (`]b2JqLTEwMDAuYmlu`), a character that must be percent-encoded in the SigV4 canonical query or the signature fails, so a broken re-sign would pass every fake test while silently truncating every large bucket's count at 1000. A 2050-object bucket (three-plus pages, seeded once and shared read-only) walks to an exact count and exact byte total, and the max_objects cap is checked at the page boundary. **Prefix encoding**: folder names with a space (`2024 vacation`), a plus (`a+b`), or a percent (`100%`) walk correctly, the recursive no-delimiter semantics count nested objects toward an ancestor folder, and a bare prefix matches literally (the reason the browser sends a slash-terminated prefix). The auth pre-flight's clean `auth_failed` classification (what the browser shows instead of a raw 403) is pinned too. Tests-only: no production change.

- **Tiered-key minting and grant attach/detach are proven against a real Garage** (`tests/wire/garage/test_key_grants.py`, 11 tests). `provision_additional_key` mints an rw/ro key onto an existing bucket; `attach`/`detach_account_key` widen and narrow an account key's reach. Each ends with a read-back a fake satisfies by construction, so only a real Garage proves the grant that landed is the grant that was asked for. Pinned: an rw key reads back rw and an ro key reads back ro (an ro key that quietly got write would let a read-only credential mutate data); `provision_additional_key`'s reverse-order rollback deletes the minted key for real when the grant against a nonexistent bucket fails; each attach tier lands its exact permission triple; and, the wire-only claim that a fake cannot vouch for, attach is a **precise SET** rather than a widen: re-attaching an owner grant as `ro` strips write and owner through `DenyBucketKey` on the complement (verified against v2.3.0), so a scope reduction actually reduces scope. Detach revokes the bucket grant while leaving the key and its other buckets intact, and an attach/detach round-trips back to no grant. Tests-only: no production change.

- **The provisioning and key-rotation orchestrations are proven against a real Garage** (`tests/wire/garage/test_provisioning.py`, 10 tests). These flows build every customer account and were covered only by fakes, which prove the agent sends the right call sequence but not that Garage answers the way the convergence reads. The wire tests pin: `provision_bucket`'s atomicity (one `CreateBucket` call binds the admin key's local alias AND its read/write/owner grant, both read back from `GetKeyInfo`) and its orphan-key rollback (a display name Garage rejects fails the bucket step for real, and the minted key must be gone afterward); the account-key **tier backstop** (a key minted without the createBucket capability is refused an S3 CreateBucket with 403, one minted with it succeeds with 200, the security claim the whole tier system rests on and one that happens only at Garage's S3 endpoint); the rotation convergence (one pass transfers every grant to the new key and a second pass reports converged, a read-only tier transfers as read-only rather than being escalated to owner, and an already-reaped old key reports converged rather than wedging the self-heal); and the leak-rotate end to end (snapshot the compromised key's buckets, reap the key object, then converge the replacement from the snapshot). Tests-only: no production change.

- **Incomplete multipart uploads are storage the quota does not govern, and the agent now sees, reports, and can reclaim them.** Measured against Garage v2.3.0 by the wire tier: an ordinary PUT past a bucket's max-size quota is refused 403, while a **multipart part past the same quota is accepted 200**. Those parts stay resident on disk, are invisible to `ListObjectsV2`, and surface only under the admin API's `unfinishedMultipartUpload*` fields, which the agent previously ignored entirely. `DeleteBucket` does not refuse a bucket holding them either, so the non-empty safety net does not cover this. Three changes close it: the state walk now carries `unfinished_upload_bytes` and `unfinished_uploads` per bucket, **deliberately separate from `size_bytes`** (folding them into usage would redefine what the capacity model means by usage, which is a sealed decision and not a reporting detail); `garage_bucket_clear` checks for in-flight uploads before claiming a bucket is empty, reporting any it left alone and naming the command that reclaims them, rather than reporting "cleared" over resident data; and a new `garage_bucket_cleanup_uploads` command wraps `CleanupIncompleteUploads` to abort them by age.
- **The clear's completion proof distinguishes "none" from "could not check".** A failed upload check reports `unfinished_uploads: null` and says so in the summary, never zero. Reporting zero on an unrun check would be the same false all-clear in a new place.
- **The credential-less purge clear aborts in-flight uploads; the ordinary clear does not.** The bucket in a purge is being destroyed, so no live customer operation is left to protect and parts left behind would be bytes nobody can reach or account for. An ordinary clear keeps them: an upload seconds old is a live upload, and `older_than_secs` on the cleanup command carries no default so nothing young is ever aborted by omission. Fail-safe stays in the KEEP direction.


- **The wire tier: the agent tested against a real Garage** (`tests/wire/garage/`, `docker/garage.test.yml`, `make garage-up` + `make test-garage-wire`). Every existing Garage test asserts what the agent *sends*; nothing asserted that Garage still *answers* the way the agent parses. That gap is exactly the shape of a Garage-upgrade regression, and closing it previously meant a real deploy. 41 tests now drive the admin API, the S3 data plane, and the state walk against a digest-pinned Garage container: the 64/16 bucket-id rule, exact-byte quota round-trip, key mint and capability revoke, permission and alias round-trips, the non-empty DeleteBucket refusal, `is_not_found` against Garage's actual error bodies, the clear drain loop against real objects, and the usage walk's exact accounting. `GARAGE_IMAGE=<candidate> make garage-up && make test-garage-wire` runs the whole thing against a Garage release before the fleet takes it. The harness self-provisions its key and bucket via `docker exec`, so there is nothing to configure and no credential to store; provisioning stays out of band because the admin API is the thing under test. The tier is structured one directory and one container per Integration (`tests/wire/<name>/`, marked `wire` plus `<name>` automatically), so a future Caddy or rclone wire suite slots in beside it with its own `make caddy-up` / `make test-caddy-wire` pair and no change to the tier's plumbing. Deselected from `make check` by the `wire` marker, so the default suite stays Docker-free and fast.
- **Two Garage behaviors pinned that the fakes had never modelled**: a DeleteObjects on an absent key returns a per-object `NoSuchKey` error inside an HTTP 200 (AWS S3 returns success), which the drain loop survives only because it measures progress by objects deleted rather than by absence of errors; and a fully-revoked key disappears from a bucket's key list rather than appearing with all-false permissions, which is what bucket-to-key attribution assumes.

### Removed

- **The orphaned Garage CLI fake** (`tests/garage/_fake_garage.py`, `tests/garage/test_fake_garage.py`) and the dead `stormpulse/garage/runner.py`. `run_garage` had no production importer left after the admin-API migration, so 1,200 lines of fake and tests-of-the-fake were exercising nothing but each other. The Garage rules they encoded live in `admin_api.py`, `bucket_resolver.py`, and the tests that cover them; the empirically-discovered ones are now pinned against a real server in the wire tier instead of against a fake.
- **`tests/garage/test_s3_integration.py`**, promoted into `tests/wire/garage/test_s3.py`. It gated itself on four `STORM_PULSE_GARAGE_TEST_*` env vars and skipped when they were unset, which is why it had never run. The wire tier hard-fails instead, naming the command that fixes it.

### Fixed

- **Unsealing a running agent no longer fires the whitelist-violation alarm on the operator's own verify block.** The seal has two enforcement layers and they are asymmetric by construction: `build_registry` excludes `run_verify_block` / `run_apply_block` when sealed (admission, built once at boot), and the dispatch recheck refuses them live (refusal only). Sealing mid-run is live because the recheck can refuse a command the boot registry still lists. Unsealing is not: the recheck can only refuse, never re-admit, and the registry is not rebuilt by an unseal or a reconnect, so an agent that booted sealed keeps the hatch commands out of its registry until it restarts. In that window a dispatched verify block fell through to the unknown-command path and emitted a `whitelist_rejection` security event with a bare `Unknown command: 'run_verify_block'`, the same signal a genuinely off-whitelist command raises. That cost a long staging hunt: the error named the wrong cause. `needs_restart_to_load` now detects the exact window (unsealed, but a hatch command is missing from the registry) on both the single-command and sequence paths and returns `failure_reason="restart_required"` with an actionable message, so the operator is told to restart the agent and the whitelist-violation signal stays clean. The `signoff unseal` CLI now says the same instead of claiming dispatch is re-enabled, which was false on a running agent, and `signoff status` names the restart when an agent may have booted sealed. ADR CORE-004 decision 6 is amended to document the asymmetry as deliberate defense-in-depth (while sealed the RCE command is not merely refused, it is not loaded at all).

### Security

- **A package containing generated bytecode is refused, not signed.** `__pycache__` directories and `*.pyc` / `*.pyo` files now fail the package scan with `F2: generated bytecode is not allowed`, on both the digest and the install-copy path (one `_validate_name` fence serves both). Bytecode is unreproducible (present or stale depending on whether the packaging environment happened to import the package, so the same source could seal under two different digests) and it is unreviewed code riding inside the artifact a seal grants `integration_load` and `command_contributor` to. Found in the field: the `buckets_gate` reference adapter shipped five tracked `.pyc` files, 52% of its sealed bytes, into the digest sealed on a live node.

## [0.3.2] - 2026-07-22

External integrations get built-in-quality setup. `stormpulse integration init <id>` drives a sealed adapter's own wizard through the host wizard engine, so a private integration is configured with typed questions, a previewed plan, and transactional apply with rollback, instead of a hand-edited `stormpulse.toml`. The rclone SDK-init path now shares that one runner.

### Added

- **`stormpulse integration init <id>`** (`stormpulse/cli/integration.py`, `stormpulse/cli/wizard_run.py`). Loads a sealed adapter through the loader (the sole sanctioned executor, so the CLI itself never imports package code and Fn7 holds), reads its declared wizard, and runs it through the P2 wizard engine: ask the typed questions, `inspect` the answers (a refusal blocks application), preview the ordered plan, confirm, then apply transactionally with a durable journal and rollback. `SdkIntegration` gains an optional `wizard` field so an external adapter can declare setup that reaches built-in parity; an adapter without one says so and points at its config section rather than crashing. Fn8 still holds: `sdk/` imports only its own submodules.

### Changed

- **`rclone init --sdk` and `integration init` share one interactive runner** (`stormpulse/cli/wizard_run.py`), extracted from the rclone path with no behavior change. Questions, preview, confirm, and transactional apply live in one place, so the built-in and external setup routes cannot drift.

## [0.3.1] - 2026-07-22

The agent learns to run code it did not ship. This release cuts the CORE-007 runtime half: a signed private integration, installed and inspected without ever executing its code, can now be operator-sealed and loaded in-process, contributing commands under a two-party, digest-bound grant. The built-in manifest is untouched; the external set loads alongside it and built-ins win every collision. The guard's `buckets_gate` adapter is the first consumer.

### Added

- **External integration runtime loader (CORE-007 P3/P4)** (`stormpulse/integrations/external/loader.py`, `stormpulse/agent/external_adapters.py`). P1 installed and verified bytes; P2 signed and inspected them; this is where a sealed package finally runs. At agent bootstrap the loader reads the sealed grants, re-hashes each installed tree against its sealed digest, and imports the adapter through a scoped `MetaPathFinder` that resolves only sealed integration ids to their immutable content-addressed tree and never touches `sys.path`. The loaded `SdkIntegration` is translated into the internal registry contract and registered alongside the built-ins; a repeated id or command name quarantines the whole external package with a named error (built-ins win), and an import, parse, or precondition failure soft-disables that one adapter while the agent and its siblings stay up. `loader.py` is the one module in `external/` allowed to execute package code; install and inspect stay provably no-execution (Fn7 becomes a per-file allowlist).
- **The command gate is a two-party rule** (CORE-007 D2). An external adapter's commands are exposed to dispatch only when its sealed grant carries `command_contributor` **and** the command-spec digest recomputed at load still matches the seal; otherwise the adapter loads for state and health but advertises no commands. Fn5 is amended: a command contributor is first-party or a sealed external adapter holding that grant.
- **Grant seal, revoke, rollback** (`stormpulse/integrations/external/grants.py`; `stormpulse integration seal|revoke|rollback|grants`). A `SealedGrantV1` is the operator's execution authority, distinct from an install receipt: sealing re-hashes the installed tree and re-checks the publisher is still active, then grants the package's requested capabilities and points the node's active pointer at it. Revocation is capability-specific (CORE-007 D3): revoke `command_contributor` to fence new dispatch while the adapter keeps loading for state and health; revoke `integration_load` to fence everything (evicts on restart). Rollback re-activates a previously sealed, non-load-revoked digest. Each is an authority act gated by `--confirm-hostname`.
- **The SDK declaration surface** (`stormpulse/sdk/declaration.py`): `SdkIntegration`, `SdkCommandSpec`, `SdkParamDef`, `SdkJobOutcome`, `SdkProgress`, `SdkConfigError`, and the shared `command_specs_digest` an author and the host both run so a manifest's declared digest cannot drift from the code. This is the whole contract an external adapter is written against (stdlib + `stormpulse.sdk` only); the host translates it to the internal registry contract at load. The SDK now ships a `py.typed` marker, so an adapter type-checks the SDK as a typed dependency.

### Removed

- **`retention_days` is gone from `[[log_groups]]`.** The agent tails and ships; it stores no logs, so the knob enforced nothing (a dead knob under the CONTEXT.md "No dead knobs" rule). `stormpulse init` templates no longer emit it, and a stale key in an existing config logs a deprecation warning instead of failing, so deployed agents keep working. Log retention is a dashboard-side concern.

### Fixed

- **`stormpulse integration publisher` with no subcommand crashed** with an `AttributeError` instead of a usage message: the `publisher` subcommand group never carried the `--config` default the CLI entry reads. The publisher subcommand is now required (a clean argparse usage error), and the entry guards a missing config so no subcommand path can crash on it. Root cause was a test gap: the CLI tests drove `run()` with a hand-built namespace and never exercised the real argument parser, so a parametrized test now parses every `integration` subcommand through the actual parser and asserts each carries its config default.

## [0.3.0] - 2026-07-09

The agent learns to move data, not just manage it. This release cuts the rclone Integration: S3-to-S3 migration as agent jobs, with credentials that never touch disk and a restore test that proves the data comes back. It is the agent half of a control-plane-orchestrated import: the agent measures, transfers, and verifies; every decision about capacity and sequencing stays server-side.

### Added

- **rclone Integration: S3-to-S3 migration jobs** (`stormpulse/rclone/`). The third Integration and the first stateless one: config, preconditions, and three job commands, registered with one manifest import and zero kernel edits. `rclone_estimate` measures a source bucket (bytes + objects; any capacity decision happens control-plane-side), `rclone_migrate` pulls it (aggregate-only progress from rclone's JSON stats, per-object names dropped on the agent; re-dispatch to resume, skip-existing makes it idempotent), `rclone_restore_test` proves data comes back (a segmented sample - the largest object, the smallest, and one per folder - round-tripped through a scratch prefix in the same bucket, verified with `check --download`, scratch deleted on every path). Credentials arrive as secret-flagged params and reach the subprocess as env vars under `RCLONE_CONFIG=/dev/null`: never argv, never a file on disk, redacted from events and logs. The subprocess env is built minimal from scratch (nothing inherits from the agent's env), endpoints are https-only, and shutdown is SIGTERM-with-grace so rclone can abort in-flight multipart uploads before dying. `stormpulse rclone init` detects the binary and writes the `[rclone]` section, so configuring a Runner box does not mean hand-editing TOML (mirrors `garage init` / `caddy init`).
- **Migration progress carries transfer stats.** `rclone_migrate` progress frames report transfer rate, ETA, and object counts alongside bytes (rclone's log level raised to INFO so its JSON stats actually emit).
- **Job results carry their command's context.** The target `bucket_id` rides as a typed event field and the job's other small params (e.g. `max_size` on a quota set) ride the attrs long tail, so a quota event says which bucket it capped and at what value. Oversized params (a caddy tenants manifest) stay off the wire.

## [0.2.1] - 2026-07-04

The events plane: one wide, structured event per unit of agent work, shipped reliably to the control plane and analyzed at read time. Rate, p95, and every future summary are queries over raw events, never agent-side aggregates, so tomorrow's question is answerable from yesterday's data. Also in this release: the kernel goes garage-free (post-mutation refresh becomes a contract capability), and the first live catch of the events plane, a caddy sync race, is fixed.

### Added

- **Wide-event emission** (`stormpulse.events`). Foundation-tier `emit()` feeding a bounded in-process buffer; events ship as `events.batch` envelopes on the metrics cadence and are released only by dashboard ack, so a connection flap never loses the events that describe it. A full buffer drops oldest and the next drain prepends a `dropped_events` event: truncation is never silent. (Additive wire change: a new envelope type; older dashboards answer it with an error envelope and nothing breaks.)
- **Emit points.** Every Garage admin call (endpoint, method, duration, status, error text), every job result (durable `failure_reason` and stderr, the record that used to evaporate with the relay), and every reconnect (recorded while disconnected, shipped on the next session).
- **Events carry their target and their command.** Per-resource admin calls attribute their `?id=` to `bucket_id` or `key_id` by endpoint family, and a `command_ref` contextvar stamps every admin call a job's handler makes with the job's dispatch ref, so one command's whole story is queryable server-side.

### Fixed

- **Caddy sync drop-in persist race.** A sync is a full read-modify-write of a region's drop-in set; two running concurrently shared `site-<id>.caddy.tmp` and the loser's rename failed with `persist_failed`. Same-region syncs now serialize on a per-region lock inside the agent, since bursts of same-region dispatches are legitimate website behavior. Found by the events plane in its first minutes live, 2026-07-04.
- **`stormpulse update` docs said pip was the default source; the code's default is git.** The README now matches the code.

The kernel goes garage-free. Post-mutation refresh becomes a contract capability instead of garage-named orchestration inside the agent, so the last integration-specific module in the kernel is deleted and the third integration inherits the whole path for free.

### Changed

- **Post-mutation refresh is a contract capability.** An integration declares `read_affected(config, state, params)`, the targeted "which resources did this mutation touch, re-read only those" planner. The kernel owns everything after: the atomic snapshot merge and the metrics push. Garage moved to it as the reference implementer; `stormpulse/agent/garage_actions.py` is deleted. (Breaking for code importing that module.)
- **State types are named protocols.** A state blob implements `StateBlob` (`to_dict()`); an integration declaring `detect` or `read_affected` implements `MergeableState` (`with_items()`, the upsert merge, previously garage-only as `GarageState.with_buckets`). (Breaking for callers of the old method name.)
- **A command's `group` must equal its integration's id**, refused at startup with a soft-disable otherwise. The group is how the kernel maps a command back to its owning integration, so the coincidence is now a checked invariant.
- **Every metrics push carries the job-load snapshot.** Previously only the periodic push did; post-mutation, detector, and refresh pushes now ride the same single envelope builder, so a push sent right after a job completes reflects the queue that just changed. (Additive wire change: `jobs` appears on more pushes.)
- **Log enrichment is a contract capability, keyed by parser.** An integration declares `log_enrichers` ("my state can enrich lines of this parser"); the kernel wires each log group's parser to its declarer and rebuilds the enricher per batch from current state. Parser keys must be disjoint across integrations (fitness-checked). With this, the kernel carries zero integration names outside the registration manifest.

## [0.2.0] - 2026-06-21

Reworks the integration system into a single-source contract. This is the point of 0.2: authoring a command is now one entry that cannot be half-registered, an integration plugs into one seam instead of two, and "refresh my state" is a generic kernel capability rather than a per-integration special case. The advertised command manifest is byte-identical to 0.1.10, so no dashboard or website change is required to run this agent.

The footgun this closes: a command used to live in two parallel name-keyed maps that had to agree but were not 1:1, a schema (`CommandDef`) and, separately, a long-running handler factory. A command added to one but not the other surfaced at runtime as `Unknown command`, `Unknown params`, or a type error mid-dispatch. That class of bug recurred through earlier integration work. There is now one `CommandSpec` per command carrying both, so there is no second map to drift against.

New contributors should start at the [Architecture guide](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Architecture), which is the readable replacement for excavating internal decision records.

### Changed

- **One `CommandSpec` per command.** `CommandSpec` replaces `CommandDef` as the single registry type. It carries the command's schema and, for a long-running command, its handler. A new `mode` field (`subprocess` | `job` | `refresh`) is how the dispatcher routes; `long_running` is now a derived property of `mode`, not a separately-set flag. The advertised wire manifest is unchanged.
- **One integration command seam.** `Integration.commands` and `Integration.long_running` collapse into a single `Integration.specs` builder, so an integration contributes its whole command surface, schemas and handlers together, through one function. Garage and Caddy moved to it as the reference implementations.
- **`garage_refresh` is now generic.** "Collect this integration's state now and push it" is a kernel-owned capability synthesized as `{id}_refresh` for any integration that declares `collect_state`. Garage gets `garage_refresh` exactly as a third-party state integration would get its own, instead of a hardcoded special case in the dispatcher.
- **Command dispatch routes on `mode`** rather than a `long_running` bool plus a hardcoded command-name check.

### Removed

- **The parallel handler-factory maps.** The garage and caddy `long_running_factories` functions and `resolve_long_running_handler` are gone; a job's handler rides on its spec. The public builders `build_garage_commands` and `build_caddy_commands` are replaced by `build_garage_specs` and `build_caddy_specs`. (Breaking for code importing the old names.)
- **The internal `garage_refresh` special-case** in the dispatcher (the `== "garage_refresh"` magic string) and the bespoke `handle_garage_refresh` ceremony, replaced by the generic refresh routine.
- **`long_running` for config-defined `[[commands]]`.** A config command is always a subprocess (a job's handler can only come from an integration), so `long_running = true` in a `[commands.*]` table is now refused at load with an actionable error instead of silently producing a command that failed at dispatch. (Breaking only for configs that set it; it never functioned.)

### Added

- **Construction-time command guard.** A `CommandSpec` rejects illegal shapes the moment it is built: a `job` with no handler, a `subprocess` without an absolute binary path, or a non-`job` carrying a handler. Half-registration is structurally impossible now, not caught by a hand-maintained list of expected command names in a test.
- **Optional `StateBlob.summary()`.** A state object may expose a one-line summary used in its refresh result (garage reports `Refreshed: N buckets`); integrations without one get a generic line.
- **[Architecture wiki guide](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Architecture).** One page: the kernel/integration model, why it is shaped this way, the security and failure models, and a worked "write your own integration" walkthrough.

### Security

- **A broken command surface soft-disables its integration instead of crashing the agent.** A spec that fails to build at startup disables that one integration with a reported reason (matching the existing integration failure model), in-repo and third-party treated identically; the kernel and every other integration stay up. The Layer-4 whitelist invariants (absolute binary path, handler presence) are enforced at construction, not by a test's name-list, so a malformed privileged command cannot be built in the first place.

## [0.1.10] - 2026-05-31

Adds `run_apply_block`, the dashboard-driven apply-block sibling of `run_verify_block` introduced in 0.1.8. The website's command-block dispatch path sends `run_verify_block` for verify blocks and `run_apply_block` for apply blocks; the agent only implemented the verify side, so apply-block "Run (Pulse)" clicks were rejected as `Unknown command: 'run_apply_block'` and the operator had to fall back to **Mark run** plus a manual SSH paste. Discovered 2026-05-29 during a playbook walk, where a vulnerability-scan step would not dispatch. The verify and apply hatches share the same seal: a sealed agent now auto-disables both. Also ships the rootless-install `--config` EUID-awareness fix queued from 0.1.9 cleanup work.

### Added

- **`run_apply_block` command.** Registered alongside `run_verify_block` in the standard command registry. Template `["/bin/bash", "-c", "{apply_command}"]`; the shell text arrives as a parameter, sized larger than the verify hatch (16 KiB cap, 600 s timeout) because apply scripts include image pulls, vulnerability scans, multi-line heredocs, and other multi-minute work that the verify limits (4 KiB, 30 s) were never sized for. Group `signoff`. Seal-gated identically to `run_verify_block`: when `stormpulse signoff seal` is in effect the agent removes `run_apply_block` from its registry and refuses any inbound dispatch with `failure_reason="signoff_sealed"`. ADR CORE-004's verify hatch and the apply hatch are one seal, two doors.
- **`stormpulse.agent.signoff_guard.APPLY_BLOCK_COMMAND` and `SEALED_COMMANDS`**. Public constants that name the seal-gated command set in one place so the dispatch-time recheck, the registry build-time check, and the sequence-pre-flight check cannot drift apart.
- **`stormpulse.init.files.default_config_path()`**. Public helper exposed via `stormpulse.init` that returns the EUID-appropriate `stormpulse.toml` path as a string. Use it as the `argparse` default for any new CLI subcommand that takes `--config`.

### Fixed

- **`--config` defaults are now EUID-aware across every subcommand.** Root → `/etc/stormpulse/stormpulse.toml` (legacy system install). Non-root → `$XDG_CONFIG_HOME/stormpulse/stormpulse.toml` (defaulting to `~/.config/stormpulse/stormpulse.toml`). Applies to `signoff` (status/seal/unseal), `caddy`, `garage`, `logging`, and `run`. `--config` still overrides. Resolved through a new shared `stormpulse.init.files.default_config_path()` helper that mirrors the existing `_default_creds_dir()` logic in `stormpulse.cli`, so future CLI subcommands that need a config-path default have one source of truth to import from instead of pasting another hardcoded `/etc/stormpulse/stormpulse.toml` constant. Original fix queued 2026-05-28 during a sign-off walk; ships with 0.1.10 alongside `run_apply_block`.

## [0.1.9] - 2026-05-26

Fixes the rootless-install footgun where `stormpulse enroll` and `stormpulse init` defaulted `--creds-dir` to `/etc/stormpulse`, regardless of who was running them. On a hardened box (no `stormpulse` system user, no write to `/etc/`), enrollment would sign the CSR successfully, mark the token used on the dashboard, then fail locally with `PermissionError` - burning the token and forcing the operator to issue a fresh one for every retry. See ADR CORE-003 for the rootless posture this is catching up to.

### Fixed

- **`--creds-dir` defaults are now EUID-aware.** Root → `/etc/stormpulse` (legacy system install). Non-root → `$XDG_CONFIG_HOME/stormpulse` (defaulting to `~/.config/stormpulse`). Applies to both `enroll` and `init`. `--creds-dir` still overrides.
- **`stormpulse enroll` no longer burns the token on local write failures.** The CLI now preflights `creds_dir` (creates it at 0o700 if missing, writes and deletes a marker file) before POSTing the CSR. A local-only failure raises before the network call, so the enrollment token is still valid on retry.
- **`stormpulse init` mode auto-detection is now EUID-based, not probe-based.** Previously `detect_mode()` probed `$XDG_RUNTIME_DIR/docker.sock` to decide between user and system mode. On fresh hardened boxes the probe races the install flow -- rootless dockerd isn't necessarily up yet -- so it would return SYSTEM and `validate_mode_for_euid` would then reject the install with "needs root". Detection now keys off `os.geteuid()` alone: root → SYSTEM, non-root → USER. `--user` / `--system` still override. Matches the `--creds-dir` fix above.

### Added

- **`stormpulse.enroll.preflight_creds_dir()`**. Public helper that validates a credentials directory is writable. Raises `EnrollError` with an actionable hint pointing at `--creds-dir`.
- **`stormpulse init` resolves missing and unowned project directories.** Previously the wizard re-prompted with "Directory not found" on missing paths and silently accepted root-owned dirs (the `sudo mkdir` without `chown` papercut). Now the wizard handles three cases. (1) Path exists and is writable → use it. (2) Path exists but isn't writable by the current user → print `sudo chown -R $USER:$USER <path>` and a "Press Enter once `<path>` is yours, or type a different path" prompt defaulting to the same path. (3) Path doesn't exist → check the deepest existing ancestor: writable ancestor → "Create it? [Y/n]" → `mkdir -p` + report owner; non-writable ancestor → skip the no-op confirm, print `sudo mkdir -p ... && sudo chown $USER:$USER ...`, then the same Press-Enter retry. Operators keep their typed path across the sudo round-trip; no subprocess `sudo`, no escalation surface.
- **`stormpulse init` offers to scaffold a placeholder `docker-compose.yml` when none is found.** On agent-first installs the compose file often doesn't exist yet (the operator is wiring the agent before installing the project's docker stack). When `detect_compose_files` returns nothing *and* the project dir is writable by the current user, the wizard now prompts: "Scaffold a placeholder at `<project_dir>/docker-compose.yml`?" - on yes it writes a minimal file with one service block (name defaults to `project_dir.name`) using `image: placeholder:latest`. The image is deliberately non-resolvable so `docker compose up` fails loudly until the operator replaces it. If the project dir isn't writable the offer is suppressed and the wizard falls through to manual entry. No escalation, never runs sudo.
- **`stormpulse init` offers to create an empty `.env` when none is found.** Same agent-first-install pattern: the project's `.env` often doesn't exist yet because secrets get added later. When `<project_dir>/.env` is missing *and* the project dir is writable, the wizard prompts "Create empty `<path>`? [Y/n]" - on yes it `touch`es the file and reports the owner, so the wizard can move on without the operator switching shells. Decline or unwritable dir falls through to the existing manual-entry/skip flow. The existing `skip` default at the manual prompt is preserved as the no-action escape.
- **`stormpulse init` remembers the pulse token across re-runs.** Operators iterating on init (because a downstream prompt broke, or to tweak one answer) had to re-find and re-type the pulse token from the dashboard every time. The wizard now reads `[agent].pulse_token` from any prior `stormpulse.toml` at the install's expected location and offers it as the prompt default - Enter keeps it, typing a new UUID replaces it. The remembered token is validated against the same UUID format the prompt enforces, so a stale or hand-edited entry that wouldn't pass anyway is silently skipped (no broken default). No new files written; reads the same config the wizard would overwrite anyway.
- **New `stormpulse update` subcommand wraps the canonical pipx reinstall.** The documented update flow was two commands (`pipx upgrade ...` followed by a `systemctl --user restart`), and the first one was a quiet footgun: this project lands fixes in `main` before bumping `pyproject.toml`, so `pipx upgrade` checks the declared version, finds no change, and tells the operator they're current while they're running stale code. `stormpulse update` instead runs `pipx install --force git+<repo>@<branch>` (default `main`) and then `systemctl --user restart stormpulse`. `--source pip [--version X.Y.Z]` switches to the pypi index for release-cut installs. `--no-restart` skips the restart and prints the command to run when ready (e.g. for batched updates across boxes). In system-mode installs (EUID 0) the restart is also skipped and the operator gets the `systemctl restart stormpulse` line to run - no subprocess `sudo`, matching the no-escalation posture of `enroll` and `init`. `pipx install --force` replaces the on-disk binary but the running process keeps the old code in memory until restart, so auto-restart is the correct default rather than a cosmetic add-on.

## [0.1.8] - 2026-05-26

Adds `run_verify_block`, the dashboard-driven verify hatch that powers the Storm Developments website's sign-off checklist auto-check feature, **and** the operator-owned seal that bounds it. The hatch is wide on purpose - the agent runs whatever HMAC-signed shell the dashboard sends - and the seal is how the operator closes it once onboarding is done so it isn't open forever. See ADR CORE-004.

### Added

- **`run_verify_block` command.** Registered in the standard command registry alongside `git_pull` and `docker_logs`. Template `["/bin/bash", "-c", "{verify_command}"]`; the shell text arrives as a parameter (4 KiB cap, no regex restriction). Group `signoff`, 30s default timeout.
- **Sign-off seal.** `stormpulse signoff seal` writes a flag file in the agent's state directory; the agent then excludes `run_verify_block` from its registry and refuses any inbound dispatch of it, returning `failure_reason="signoff_sealed"`. `stormpulse signoff unseal` removes the flag for re-verification; `stormpulse signoff status` reports the current state. The flag is operator-owned by filesystem permissions - neither the dashboard nor a `run_verify_block` payload can flip it.
- **Dispatch-time recheck.** The seal is re-stat'd on every incoming `command.request` and `command.sequence`, so an operator sealing mid-run takes effect for the next command without an agent restart.
- **Register-payload `signoff_sealed` flag.** Agents that have shipped the seal report current state to the dashboard on every (re)connect, so the dashboard's verify UI can reflect it without a separate poll.
- **`stormpulse.signoff` module.** `SignoffState` and `state_dir_from_db_path`. Co-located with the nonce DB.

### Changed

- **Trust boundary, named and bounded.** This is the first registered command whose shell text travels on the wire (HMAC-signed by the dashboard) rather than being baked into the agent. Older built-ins ship templated shell with operator-supplied parameters filling pre-defined slots (`docker_service_name`, `tail_lines`); `run_verify_block` accepts a full opaque shell string from the dashboard. The seal bounds this in time: while unsealed (the onboarding window) the dashboard can dispatch any verify shell; once sealed (post-onboarding) the registry has the same shape it had pre-0.1.8 and the hatch is gone until the operator unseals on the host. The trust shift is now an explicit, operator-controlled window rather than a perpetual capability. ADR CORE-004 records the rationale and follow-ups (notably optional `bwrap` confinement of the verify shell).

## [0.1.7] - 2026-05-25

Adds rootless / user-mode install so Storm-hardened boxes (rootless docker, no `docker` group) can run the agent without weakening the hardening posture. See ADR CORE-003.

### Added

- **User-mode install.** `stormpulse init` now auto-detects rootless docker via `$XDG_RUNTIME_DIR/docker.sock` and installs as a user systemd unit at `~/.config/systemd/user/stormpulse.service`. Config + creds live under `~/.config/stormpulse/`, data under `~/.local/share/stormpulse/`. The user unit sets `DOCKER_HOST=unix://%t/docker.sock` so the agent's `docker compose` calls reach the per-user rootless dockerd. Force the mode with `--user` or `--system` flags.
- **`stormpulse migrate-to-rootless` subcommand.** Converts an existing system install in-place: stops the system unit via sudo, copies creds from `/etc/stormpulse/` to `~/.config/stormpulse/` and re-chowns to the invoking user, translates the TOML paths, writes the user systemd unit, and starts it. Cryptographic identity is preserved - no re-enrollment. Old install left in place for rollback (`sudo systemctl enable --now stormpulse`); operator removes it manually once the new agent is verified healthy.
- **Linger check.** The init wizard warns if `loginctl enable-linger $USER` is not set, since user units stop at logout without it. Playbook `001-ubuntu-baseline` already enables linger for the admin user.
- **`stormpulse.init.mode`**: `InstallMode` enum (SYSTEM, USER), `detect_mode()`, `resolve_mode()`, `validate_mode_for_euid()`. Public surface for future tooling that needs to know how the agent is installed.

### Changed

- **`stormpulse init` mismatch errors are clearer.** Running `stormpulse init --user` as root now fails with *"Rerun without sudo for user mode. The user systemd unit must be owned by the unprivileged user that runs rootless docker."* Running `stormpulse init` (no flags) on a system without root or rootless docker fails with a message that points at the right resolution (sudo for system, or pass `--user`).
- **`run_init()` signature**: gains an optional `mode: InstallMode | None` parameter (default `None`, which auto-detects). Existing callers that omit it keep working.
- **`render_systemd_unit()` signature**: gains optional `mode`, `agent_bin`, `config_path` keyword arguments. The original positional `project_dir` call still produces the system unit unchanged.
- **`run_system_setup()` signature**: gains optional `mode` parameter. In user mode, skips the docker-group `usermod` and the recursive `root:stormpulse` chown - the agent runs as the operator who already owns the project directory.

## [0.1.6] - 2026-05-18

Adds Storm Pulse's first Caddy integration, enabling per-region custom-domain hosting on regional VPS hosts.

### Added

- **Caddy integration.** New `[caddy]` config section enables Storm Buckets's per-region custom-domain hosting. Run `stormpulse caddy init` to set up. See [Caddy Integration](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Caddy-Integration).
- **Boot-time Caddyfile import check.** The agent refuses to start if the main Caddyfile does not import the configured drop-in path - catches "fragment written but never served" misconfigurations at boot, not weeks later when a customer activation hangs.
- **`caddy_json` parser ships TLS cert events.** Log lines from `tls.*` loggers now pass through with cert-lifecycle fields preserved (`logger`, `msg`, `identifier`, `names`, `error`). Previously: silently dropped.

### Changed

- `ParamDef` now supports `max_bytes` for opaque-content params; declarations must set at least one of `pattern` or `max_bytes`. Affects custom-command authors only if they ship multi-line content params. See [Customize Commands - Parameters](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Customize--Commands#parameters).

## [0.1.5] - 2026-05-18

Adds customer bucket provisioning, alias management, and additional data-plane operations to the Garage integration. Lowers the default manifest cadence to 30 seconds.

### Added

- **Customer bucket provisioning commands.** `garage_provision_customer_bucket`, `garage_delete_provisioned_bucket`, `garage_provision_additional_key`, `garage_rotate_customer_key` - long-running, dispatched by Storm Buckets. See [Garage Integration - Customer bucket provisioning](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Garage-Integration#customer-bucket-provisioning).
- **Data-plane commands.** `garage_bucket_set_cors` (configure CORS rules) and `garage_walk_bucket_stats` (count objects and bytes under a prefix). Long-running, use the SigV4 client introduced in 0.1.4.
- **Alias management commands.** `garage_bucket_alias_global_add`, `garage_bucket_alias_global_remove`, `garage_bucket_alias_local_add`, `garage_bucket_alias_local_remove`. See [Garage Integration - Aliases](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Garage-Integration#aliases).
- **Tiered permission commands.** `garage_bucket_allow_rw` and `garage_bucket_allow_ro` split the `garage_bucket_allow` flow by tier, avoiding a conditional `permissions` parameter.

### Changed

- **Manifest cadence default lowered to 30s** (was 300s). Out-of-band Garage changes now reconcile in ≤30s. Existing installs should edit `state_push_interval_seconds = 30` in `stormpulse.toml`, or re-run `stormpulse garage init`.
- Provisioned bucket key names now use hyphens instead of underscores. Affects newly-provisioned keys only.
- `garage_delete_provisioned_bucket` orchestration now handles local aliases (detaches them before deleting the bucket) and cleans up orphaned keys (deletes keys whose only access was to the deleted bucket).

## [0.1.4] - 2026-05-05

This release introduces a long-running command pattern in the Storm Pulse protocol and ships the first command that uses it: `garage_bucket_clear`. It also extends the agent with a small, auditable SigV4 S3 client (no boto3) for talking to a local Garage data-plane endpoint.

### Added

- **Protocol: long-running command pattern.** New `command.progress` message type and `long_running` boolean on command metadata. Long-running commands emit one or more progress events between the originating `command.request` and the terminal `command.result`. See [Protocol Specification - Long-running commands](https://git.stormdevelopments.ca/official-public/storm-pulse/wiki/Protocol-Specification#long-running-commands).
- **Agent job manager** (`stormpulse/commands/jobs.py`). Generic asyncio task substrate that any long-running command handler can plug into. Handles spawning, progress emission, terminal-result construction, and cancellation on agent disconnect. One `JobManager` per active WebSocket connection; jobs do not survive reconnects.
- **`garage_bucket_clear` command.** Bulk-deletes every object in a bucket via the local Garage S3 endpoint. Marked `long_running=true` and `sensitive_output=true`. Required params: `bucket_name`, `s3_endpoint`, `region`, `access_key_id`, `secret_access_key`. The customer's secret rides in the signed envelope, lives in agent process memory only for the job's lifetime, and is never persisted, never logged, and never appears in result payloads.
- **Hand-rolled SigV4 S3 client** (`stormpulse/garage/s3.py`). Two operations only - `list_objects_v2` and `delete_objects` - plus a `head_bucket` pre-flight. Built on stdlib + `cryptography` (already a runtime dep). No boto3, no new dependencies. SigV4 implementation verified against the AWS-published `get-vanilla` test vector.
- **Structured failure reasons for `garage_bucket_clear`:** `auth_failed` (HeadBucket rejected creds), `partial_failure` (DeleteObjects reported per-object errors - overall job marked failed; bucket counts left untouched), `os_error` (HTTP-layer failure during list or delete).
- **Top-level extras on `command.result`.** Long-running commands report command-specific summary fields at the top of the payload alongside the standard result fields. `garage_bucket_clear` reports `deleted_count`, `failed_count`, `errors[]` (each `{Key, Code, Message}`, max 10), `duration_seconds`, and `error` on failure.

### Changed

- `make_command_result(...)` now accepts an optional `extras` keyword argument. Extras merge into the wire payload at the top level. Used by long-running commands to deliver per-operation summary fields without inventing a new message type.
- `CommandDef` gains a `long_running: bool = False` field. Existing built-in commands and config-defined custom commands continue to behave identically; the field is opt-in.
- `register` payload's per-command metadata now includes `long_running`. Older agents that don't set it: dashboards should treat the absent field as `false`.
- Versioning rule clarified: new message types added within v1 are *additive but not silently ignored* - current parsers reject unknown types with `ProtocolError`. Deploy dashboard updates before agent updates that emit new message types.

[Unreleased]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.8.2...HEAD
[0.8.2]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.8.1...v0.8.2
[0.8.1]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.8.0...v0.8.1
[0.8.0]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.7.0...v0.8.0
[0.7.0]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.6.0...v0.7.0
[0.6.0]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.5.1...v0.6.0
[0.5.1]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.4.1...v0.5.1
[0.4.2]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.4.1...v0.4.2
[0.4.1]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.4.0...v0.4.1
[0.4.0]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.3.2...v0.4.0
[0.3.0]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.2.1...v0.3.0
[0.2.1]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.2.0...v0.2.1
[0.2.0]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.1.6...v0.2.0
[0.1.9]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.1.8...v0.1.9
[0.1.6]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.1.5...v0.1.6
[0.1.5]: https://git.stormdevelopments.ca/official-public/storm-pulse/compare/v0.1.4...v0.1.5
[0.1.4]: https://git.stormdevelopments.ca/official-public/storm-pulse/releases/tag/v0.1.4
