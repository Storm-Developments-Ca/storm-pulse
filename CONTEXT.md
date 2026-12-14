# Storm Pulse

A server-management agent for every box in a fleet: outbound-only,
mTLS + HMAC authenticated, with a whitelisted command surface. It manages Garage
and the host's edge services on the operator's behalf.

## Language

**Blast radius**:
The set of host resources a compromised agent can reach: the operator user's
home and its rootless-Docker namespace, and through it the Garage container and
the locally-held admin token, but not host root.
_Avoid_: root-equivalent

**Rootless**:
The only way Pulse installs and runs. A sudo-less operator user against rootless
`dockerd`: no docker group, no system user, no host root. Every `stormpulse`
command refuses UID 0.
_Avoid_: user mode (there is no other mode to contrast it with)

**Control plane**:
The server-side system that maps Garage identifiers to
accounts, runs the quota control loop, and dispatches HMAC-signed commands to the
agent. The thing on the other end of the agent's wire. In ADRs, name it the
control plane, not by repo.
_Avoid_: the website, the dashboard (that is only its
UI surface, wrong for server-side control-loop work)

**Operator**:
The person who runs a node: installs the agent, holds its host user, seals or
unseals its hatches, narrows what a contributed package may touch. Every decision
about one box is theirs. Not the project's decision-maker.
_Avoid_: operator for a project decision (that is the **Maintainer**), admin.

**Maintainer**:
Whoever rules on this project's design: names the five characteristics, seals an
ADR by commit, resolves a review. "Maintainer seal" and "maintainer-ruled" in an
ADR mean that. One person today, a role by name so the docs read the same when it
is not.
_Avoid_: operator (the person running a node), owner.

**Kernel**:
The part of the agent that runs on the node and is not an Integration: what the
running agent loads from Foundation, Framework, the Core Features and `agent/`. It
does the work every install shares (connect, prove identity, dispatch commands, ship
metrics and logs, run jobs) and names no Integration; it iterates whatever registered
itself. "Storm Pulse is a kernel with Integrations plugged in" is the one-sentence
architecture (CORE-000, wiki Architecture page).
_Avoid_: core alone (ambiguous with Core Feature), the agent (that is the whole
program, Integrations and Tooling included).

**Tooling**:
The command line and the setup framework: `cli/`, `init/`, `wizard/`, each Feature's
`init` step and `status.py`. A person runs it; the running agent never loads it.
Neither kernel nor Integration (CORE-000, amended 2026-11-28).
_Avoid_: CLI alone (setup is not a command), installer, scripts.

**Feature**:
A capability surface in the CORE-000 import model: a module or subpackage in the
Features layer that imports down only and never a sibling Feature. Size-agnostic
(`metrics.py` and `garage/` are both Features). Defined by the import rule, not by
what it talks to. Every Feature is either a Core Feature or an Integration.

**Integration**:
A Feature that drives an external system and implements the Integration contract
(garage, caddy, rclone; later Nextcloud, Forgejo). A sub-type of Feature: every
Integration is a Feature, not every Feature is an Integration. The kernel reaches an
Integration only through the contract registry, never by name. Use "Feature" for
import/layer talk, "Integration" for the contract that registers config, commands,
and runtime surfaces.
_Avoid_: plugin (implies a third-party runtime loader, a separate unsealed decision)

**Component**:
One versioned piece of a node that an Integration, or the agent itself, declares on
every register: a name, a version, and a digest where it has one. The daemon an
Integration fronts, the binary it drives, the package it ships. A control plane reads
the list as the node's software inventory. An Integration declares its Components or
states why it has none.
_Avoid_: service (the older host probe list in `system_inventory.py`), package (a dpkg source package, reported on its own message)

**Core Feature**:
The other sub-type of Feature: one the kernel wires by name and every install
carries (`logging/`, `signoff/`, `metrics.py`, `enroll.py`, `status.py`,
`system_inventory.py`). Same import rule as an Integration, no contract, not
pluggable. A Feature is one or the other, never both.
_Avoid_: capability (CORE-005's word for a contract hook such as `log_enrichers`),
service (a systemd unit or a Garage service on the node), built-in.

**Runner**:
A Pulse box whose configured Integration is rclone and nothing else: it runs
migration/backup jobs (source -> fleet storage) in isolation from the storage nodes, so a
multi-hour pull cannot starve a storage node's own job slots. Same agent binary,
different `[integration]` config. Tenant file data transits the runner in
flight; it is never the resting place for that data.
_Avoid_: migration server (implies a separate service; it is a Pulse agent),
worker (overloaded; the JobManager already has "jobs").

**Investigation**:
A named, one-shot diagnostic run (`stormpulse investigate <name>`) that
executes a fixed set of checks non-interactively and prints a Case file.
One engine, two doors: agent-core investigations live under the bare
command; an Integration declares its own on its descriptor (a contract
surface alongside commands and state readers), surfaced as
`stormpulse <integration> investigate <name>`. Human-first output: each
check explains what it means, and guidance lives in the report's prose,
never in interactive prompts.
_Avoid_: wizard (implies interactive stepping; the guidance is in the
output, the run is one-shot and scriptable)

**Case file**:
An Investigation's output: one Verdict per suspect with its evidence
line, then suggested next moves and named open questions (things only
the operator can answer, e.g. "was that reboot you?"). Ruling a suspect
out is a first-class finding, not the absence of one.

**Verdict**:
The per-suspect result inside a Case file. Exactly three values:
CLEARED (ruled out, evidence stated), IMPLICATED (evidence points
here), INCONCLUSIVE (could not check; names precisely what is missing
and the command that would supply it - a check that cannot see must
say so, never print nothing).
_Avoid_: pass/fail (loses the checked-and-ruled-out vs no-alarm
distinction), acquitted/convicted (overstates what one check proves)

**External integration (adapter)**:
A signed, operator-sealed integration package installed onto an agent
without entering the public tree (CORE-007). Fully trusted in-process
code once sealed, equal in privilege to a built-in Feature. It authors
against the SDK declaration surface only, never the internal registry
directly.
_Avoid_: plugin (implies an untrusted third-party ecosystem, which the
in-process tier explicitly is not), first-party integration (that is the
built-in tier registered in `integrations_manifest.py`)

**SDK declaration surface**:
The versioned Foundation-layer types (`SdkIntegration`, `SdkCommandSpec`,
...) an external adapter declares its integration and commands with. The
loader translates a declared adapter into the internal
`registry.Integration` + `config.CommandSpec` at load time. The single
stable contract an external package is written against; keeps the SDK
Foundation-pure (Fn8).

**Grant seal**:
The per-agent operator act (distinct from the install receipt) that
authorizes loading an installed package and binds its digests +
granted capabilities. A receipt attests bytes were installed; only a
grant authorizes execution. Loading reads grants, never receipts.
_Avoid_: install (that is byte provenance, not authority)

**Capability-specific revocation**:
Revocation fences, it does not unload, and is per-capability: revoking
`command_contributor` stops new command dispatch while the adapter keeps
loading for state/health; revoking `integration_load` fences every new
callback and evicts the code only on agent restart (CORE-007 D3).

**Pending key**:
`agent-key.pem.new`, the key a cert renewal is waiting to have signed. Kept
across failed attempts so a retry sends the same public key (CORE-010 decision 2).
_Avoid_: stale key, leftover (it is live state, not junk to delete)

**Release catalog**:
What a release pins publicly: every in-tree command and Integration under
`contract_digest`. A locally loaded adapter is outside it, so a grant never
moves the digest.

**Session compatibility**:
One connection's verdict: the agent's `contract_digest` against the one in
`register.ok`. A mismatch pauses commands with recovery guidance; metrics,
logs and events still flow. Not a grant, not node config.

**Hint file**:
A JSON file at `[garage] hint_file`, written by another process on the box,
naming bucket ids to re-read before the five-minute walk. Trusted only past
seven checks; a refused file costs a re-read, never steers one.

**Bad device**:
In a `zfs` / `pool_reading`, a data or log vdev that is not `ONLINE` or shows a
count above 0, or a spare that is `FAULTED`, `UNAVAIL` or `REMOVED`. An idle
`AVAIL` spare is not one. The agent lists them; it never judges the pool.

**Checkpoint**:
A log group's stored position: the end of what the control plane has ACKed
with nothing unconfirmed before it. Shipping resumes from it; it never moves
past a line that was read but not ACKed.
_Avoid_: cursor (journald's own token), offset (files only)

**Rewind**:
A streaming Docker source restarting its follow from the checkpoint because a
batch it read was lost unACKed. Lines after the checkpoint ship again: at
least once, never skipped.

**Quiet batch**:
An empty `log.batch` a log group sends when its source was read and held
nothing new, at most once an hour. It means "read and empty", never "could not
read".
_Avoid_: heartbeat (that is the agent's, not a group's)

**Read failure**:
A log read that could not run: the source, or the tool that reads it, was not
there or did not answer. Said as an event with a reason from a closed list,
never as a batch.
_Avoid_: empty read (an empty read ran)

**Writes reading**:
One look at how a Garage node serves writes: S3 write rates and latency first, then queue levels, IO pressure and the data and metadata disks by device or pool name. It names the workers Garage reports busy (Garage's own titles, at most 8) and carries each storage's writes, reads and bytes a second. Rates are over the real time since the previous reading. The agent sends the latest every five minutes as `GarageState.writes` and never judges it; `health` judges two taken 10 seconds apart (CORE-016).
_Avoid_: health check (that is the Investigation)

## Privacy by design

Pulse is built so the agent has almost nothing to hold and therefore
almost nothing to leak. The principles, in force for every new
capability:

**Data minimization**:
The agent processes as little personal information as the job allows.
Its only personal-data path is log shipping; metrics, telemetry, and
cert-lifecycle events carry infrastructure metadata, not people. A new
log source or parser states what personal data rides it before it
merges, and prefers carrying none.

**Ship and forget**:
Retention is enforced control-plane-side. The agent is not a store of
personal information; nothing it writes locally is a long-term record
of anyone.

**Ephemeral secrets**:
Customer-capable credentials exist in process memory for a job's
lifetime only. Self-minted temporary keys are destroyed with the job.
Secrets never appear in logs, command results, or on disk.

**No dead knobs**:
A configuration setting either enforces something or it does not
exist. A field that looks like a privacy control but is consumed by
nothing misleads the operator reading the config.

**Protective defaults**:
Any operator deploying Pulse gets the privacy-protective option by
default, without deployment-specific context or extra configuration.

## Reading the agent under load

When the control plane shows reconnect churn (`1011 keepalive ping
timeout`, `timed out during handshake`, `no close frame received or
sent`), the question is which side starved: the agent's box or the
control plane. The error strings decide direction first:

- **`sent 1011 ... keepalive ping timeout`**: a websocket ping went
  unanswered for 20 s. Either the peer stalled, or this process's own
  event loop was too starved to read the pong. Not proof of a remote
  fault on its own.
- **`timed out during handshake`**: a reconnect attempt the control
  plane could not accept within 10 s. Points at the backend or the
  path to it.
- **`no close frame received or sent`**: abrupt TCP death, the
  signature of a process being killed or restarted, on either end.

The agent's steady-state work is a small set of loops, each with a
known log signature. In load order:

- **Garage admin walk** (`integration_state_loop`): one full
  O(buckets) state collection per metrics push interval, in a worker
  thread; with a hint file, a membership diff a minute, the full walk
  every five, and only hinted buckets in between. The on-demand `garage_refresh` command runs the same walk
  with no debounce or rate limit; a client looping refresh is the one
  unbounded path to Garage's admin API (jobs are capped, refresh is
  not). Signature: INFO `Sent result for 'garage_refresh'` with
  `duration_ms`.
- **Log shipping** (`log_loop`, one per group): tail, parse, batch,
  ship. Bounded at 200 lines per batch, 1000 lines per tailer read,
  4 KB per line. A full batch is followed by the next read on its ACK, so
  a backlog ships at ACK pace, not one batch an interval; a pull group
  with a batch in flight reads nothing until that ACK or the 30 s prune.
  Signature: INFO `Shipped log.batch ... lines=N declined=N
  dropped=N duration_ms=N`. `duration_ms` pinned near
  `ship_interval * 0.9` is the streaming tailer's deliberate drain
  window, not a stall. `declined` counts lines the parser read and
  leaves out by rule: for `garage_s3`, read-only admin polls (the
  agent's own periodic walk) and requests naming no key. `dropped`
  counts lines the parser could not read. A steady `lines=0
  declined=N dropped=0` drumbeat is a healthy filter on a quiet node;
  `dropped` rising with `lines=0` is a format mismatch, and `docker
  logs --timestamps <container> | tail` shows the line.
- **Jobs** (`JobManager`): long-running commands, max 6 concurrent,
  serialized against the Garage admin API. One manager for the agent's
  life: a started job runs on across a reconnect and its answer is
  resent until acked (CORE-017).
- **Heartbeat**: one tiny send per interval. It is the canary, never
  the load.

Windowing the journal to an incident is `stormpulse logs` with the
passthrough flags:

```
stormpulse logs --since "06:00" --until "07:10"        # whole window, one shot
stormpulse logs --since "2 hours ago" -g "1011|Reconnecting|Connection closed"
stormpulse logs -g "Shipped log.batch"                 # live shipping cadence
stormpulse logs -g "Sent result"                       # command/refresh traffic
```

Every drop is also recorded as a `reconnect` wide event while the
agent is offline and shipped once a session resumes, so the flap
window itself is never a telemetry blind spot.
