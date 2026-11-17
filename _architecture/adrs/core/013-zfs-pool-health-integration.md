---
adr:
  id: "CORE-013"
  title: "ZFS pool health is a built-in Integration that reports on every poll"
  status: "Accepted"
  date: "2026-11-17"
  authors:
    - "Mathew Storm (maintainer, decisions)"
    - "Claude (draft)"
  tags: ["integrations", "zfs", "events", "monitoring"]
---

# ADR: ZFS pool health is a built-in Integration that reports on every poll

**Tier: timeless.** Grilled 2026-11-17, maintainer-ruled, sealed the same day in
the commit that adds this file. Not built yet. Verify against `stormpulse/zfs/`
once it exists.

## Context

A host that keeps its data on ZFS loses a disk silently unless something is
watching. Pool state alone is not the signal: a pool can still import and
report itself usable while files on it are already unreadable, so a monitor
that reads only `ONLINE` calls that healthy. The agent already has the two
rails this needs, the Integration contract ([CORE-005](005-integration-contract.md))
and declared wide events ([CORE-011](011-wire-protocol-v2.md) d6).

## Decision

1. **A built-in Integration, `zfs`, off unless the host's config enables it.**
   It sits beside `caddy` and `garage`. It is read-only and declares no
   command of its own.
2. **The agent polls; nothing is pushed to it.** It runs `zpool status -j`
   with a fixed argv, no shell, every 300 seconds. The argv carries
   `--json-int`: by default ZFS prints counts as rounded strings (`"1K"`,
   `"1.03K"`), measured in `tests/zfs/captures/`. The contract gives periodic
   state one cadence ([CORE-005](005-integration-contract.md) d9), so the 300
   seconds is the reader's own sub-cadence, as garage's are, never a new knob
   on the loop. JSON status needs OpenZFS 2.3 or newer; on an older host the
   Integration disables itself with that reason.
3. **One reading per pool on every poll, not on change.** A consumer that
   reads the newest reading sees a fault for as long as it lasts, however
   often old events are pruned, and a host that stops reporting is told apart
   from a healthy one.
4. **A reading carries what an alarm needs.** The pool's name and state, its
   data error count, its summed read, write and checksum error counts, scrub
   and resilver status, and a capped list of the bad devices, as ZFS names
   them: a data or log device that is not `ONLINE` or shows errors, or a spare
   that has failed. An idle spare reads `AVAIL` and is healthy. Healthy
   devices are not listed.
5. **The same read feeds the state blob.** `collect_state` returns every pool
   with every device, in a wire shape declared per
   [CORE-008](008-declared-wire-shape-for-emitted-state.md), so a control plane
   can draw the pool without a second read.
6. **The agent reports; it does not judge.** What counts as an alarm (a pool
   not `ONLINE`, data errors, device errors, missing readings) is the control
   plane's rule. The agent never mutates a pool: no `clear`, `scrub`,
   `replace` or `import`. It runs two `zpool` verbs and no other: `status`
   to read, and `version` once at start for the 2.3 gate.

## Considered options

- **A ZED zedlet pushing events.** Faster by minutes, but it adds a host-side
  script and a spool, and a stopped ZED reads as health. Refused.
- **Events on change only.** Fewest events, but a fault older than the
  consumer's retention disappears, and a dead poller is silent. Refused.
- **One reading per device.** Full per-disk history at many times the events,
  most of them saying nothing changed. Refused; the state blob carries devices.
- **An external Integration.** The sealed private tier ([CORE-007](007-external-integration-loader-and-command-contributor-grant.md))
  is for integrations that need a trust grant. This one holds no secret.

## Consequences

- New wire contract: one event source and the `zfs` state shape. Both are
  declared, so Functions 16 and the CORE-008 check cover them.
- `collect_state` brings the synthesized `zfs_refresh` command, so the release
  that ships this changes its command manifest.
- The readings name pools and devices only. No user data, paths or file names
  leave the host, including the files ZFS lists under permanent errors: the
  count is sent, the names are not.
- Not verified at drafting: that the agent's user may run `zpool status`
  without privilege in rootless install mode ([CORE-003](003-rootless-install-mode.md)).
  The build settles it before the argv is fixed.
