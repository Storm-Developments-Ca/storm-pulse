---
adr:
  id: "CORE-016"
  title: "Garage sends a writes reading every five minutes; the control plane judges it"
  status: "Proposed"
  date: "2026-12-05"
  authors:
    - "Maintainer (decisions)"
    - "Claude (draft)"
  tags: ["garage", "wire-protocol", "observability", "privacy"]
---

# ADR: Garage sends a writes reading every five minutes; the control plane judges it

**Tier: timeless.** Grilled and read back 2026-12-05, maintainer-ruled. Proposed until the maintainer seals it. Verify against `stormpulse/garage/writes.py`, `stormpulse/garage/host_disks.py`, `stormpulse/garage/writes_sampler.py`, `GarageWrites` in `stormpulse/garage/writes_blocks.py` and `GarageStateReader.collect` in `stormpulse/garage/state_reader.py`. Garage source lines are from its v2.6.0 tree.

**Architectural Characteristics:**

- **Auditability.** The control plane sees how well a Garage node serves writes, not only whether its background workers are moving.
- **Availability over freshness, at decision 5.** A reading that hangs delays the next reading and nothing else: state collection and `garage_refresh` never wait for it.
- **Security over detail, at decision 6.** The reading names a disk or a pool, never a path, a bucket or a key.

## Context

The garage `health` Investigation used to read only the container log. One maintenance line was enough to implicate the node, and a log with no restart lines cleared it. It never asked Garage how it was serving.

The maintainer watched a node under severe write contention while its Merkle queue was shrinking. The queue looked healthy and the customers were not being served. The standard since then: monitoring tells whether customers are served well, not merely whether background workers make progress.

Garage serves the numbers this needs. `/metrics` has cumulative S3 request, block write and table insert histograms. `GetNodeStatistics` has the queue lengths. The host has `/proc/pressure/io`, `/proc/diskstats` and, on ZFS, `zpool iostat`, run from the absolute path `[garage] zpool_binary` names (default `/usr/sbin/zpool`), never from `$PATH`.

## Decision

1. **The reading leads with service numbers.** S3 write requests a minute, their mean and p95 latency, S3 write errors a minute, bytes written a second, block write latency and metadata write latency. These are what a customer feels. Queue lengths and disk numbers come after them as context.

2. **Rates divide by real time.** Every rate is the change in a cumulative counter over the real seconds between two readings' own monotonic times, never over a configured interval. A gap with no writes gives no latency (`null`), never 0 ms. A counter that went backwards (Garage restarted, a pool re-imported) gives `null`.

3. **Most queue lengths are schedules, so they are sent and not judged.** A dropped block reference is queued 610 seconds ahead (garage `src/block/manager.rs:49`, `:504-514`). A table tombstone waits 24 hours before collection (`src/table/gc.rs:33`, `:407-408`). A failed resync backs off from 60 seconds to 64 minutes (`src/block/resync.rs:36-46`), and the resync length counts due and future entries alike (`resync.rs:100-103`). A long GC or resync queue can be perfectly healthy. The insert queue has no built-in wait (`src/table/queue.rs:15-66`) and is sent, not judged yet, until real numbers rule a limit.

4. **A draining Merkle queue is still a suspect.** The Merkle todo queue has no built-in wait either (`src/table/queue.rs:15-66`). Shrinking means the updater is working, not that writes are served: the node above drained while customers waited. The reading sends the length and one of five state words against the previous reading: `empty` (0 at both readings), `draining`, `accumulating`, `stalled` (unmoving above 0), or `disabled` when garage.toml sets `disable_merkle_updater` (`src/util/config.rs:33`). With the updater off the queue sits at 0, so the state comes from garage.toml, not the queue.

5. **One reading every 300 seconds, off the collect path.** The garage state reader polls a sampler on every collect. The sampler returns its cached reading at once and, when 300 seconds have passed since the last start and none is running, starts the next on a daemon thread of its own. The thread holds only the sampler's lock, never the reader's collect lock, so a hung Garage blocks neither the periodic collect nor `garage_refresh`, and a second reading never starts while one runs. Every call in a reading has a 5 second timeout.

6. **The reading rides `GarageState` as one field, `writes`.** It holds the latest reading: when it was taken, how long it took, the service rates against the previous reading, the queue levels, IO pressure, and the data and metadata storage by device or pool name with their write latency, busy percent and throughput (on ZFS, the pool's latency and the worst member disk). It also names up to 8 of the workers Garage reports busy or throttled, beside their count, and gives each storage's writes, reads and bytes read a second (on ZFS, summed over the pool's leaf devices from `/proc/diskstats`, the same kind of number as the pool row of `zpool iostat`, which also counts each mirror copy). A part that failed is `null` and named in `failed` with a closed reason word. `writes` is `null` until a reading succeeds, the same between readings, and rates are `null` on the first. A reading where every part failed is not kept: the last good one stays, and its `taken_at` shows its age.

7. **The agent sends numbers, never a verdict.** The control plane holds the history, the limits and the paging policy, and can change a limit without a fleet rollout. The agent's only judgment stays in `stormpulse garage investigate health`, which a person runs.

8. **Both digests move, deliberately.** `GarageState` is wire interface, and the v1 `digest` covers `integrations`, so a new field moves it as well as `contract_digest`. The control plane updates first, then the agents.

## Alternatives turned down

- **An event per reading.** A second channel with its own buffer pressure, for a value that is state: the latest reading replaces the last.
- **A verdict on the wire.** It would freeze limits that do not exist yet into every agent, and the control plane cannot draw a verdict.
- **Reading on the collect path.** A slow Garage would hold `_collect_lock` and stall bucket state and `garage_refresh` with it.
- **An agent loop for the sampler.** An async loop beside `integration_state_loop` avoids a raw thread, but needs a new hook in the Integration contract for one Integration's sub-cadence, which CORE-005 decision 9 keeps inside the reader.
- **Judging the GC and resync lengths.** They are schedules (decision 3). Judging them pages on healthy nodes.

## Privacy

- **What data:** Garage's own counters and queue lengths, `/proc` pressure and disk counters, the names of the block devices or ZFS pools that hold Garage's data and metadata, and busy worker names, which are Garage's own fixed worker titles (`Block resync worker #1`, `object Merkle`), not customer data. No path, bucket, key, object, client address or log line.
- **What purpose:** telling the operator whether a Garage node serves writes well, and drawing it over time.
- **What bound:** the wire classes in `stormpulse/garage/state.py` have no field for a path or an identifier, and `Look.since`, the one place a reading is built, never receives the host paths (`StoragePaths` stays in the `Looker`). Reasons are closed words.
- **Who sees it:** the operator of the control plane the agent is enrolled with.

The reading carries no personal information.

## Consequences

- Both digests move (decision 8). Older agents send `GarageState` without `writes`; a consumer reads a missing field as no reading.
- The first raw thread in `stormpulse/` is the sampler's (decision 5). It is a daemon, so shutdown never waits on a hung Garage.
- The first push after start carries `writes: null`; the second reading, five minutes later, is the first with rates.
- Limits for S3 write latency, disk latency and the insert queue are left to the control plane once real numbers exist.
- Not changed here: Garage does not expose due work or the age of the oldest overdue GC or resync entry. That is a change to Garage itself.

## Operability

Nothing to configure. `stormpulse garage writes` prints the same numbers as a table, and `stormpulse garage investigate health` judges two readings 10 seconds apart.
