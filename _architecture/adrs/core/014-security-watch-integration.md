---
adr:
  id: "CORE-014"
  title: "security_watch is a built-in Integration that rates what happens on the host"
  status: "Accepted"
  date: "2026-11-26"
  authors:
    - "Maintainer (decisions)"
    - "Claude (draft)"
  tags: ["integrations", "security", "events", "privacy"]
---

# ADR: security_watch is a built-in Integration that rates what happens on the host

**Tier: timeless.** Grilled 2026-11-26, maintainer-ruled, sealed in the commit that adds this file. Not built yet. Verify against `stormpulse/security_watch/` once it exists.

## Context

A bot that gets a shell fingerprints the box first (`uname -a`, `/proc/cpuinfo`) and downloads the
build that fits. A web control plane sees its own requests and nothing that happens on the host. The
agent already has the rails: the Integration contract ([CORE-005](005-integration-contract.md)), a
built-in read-only sibling in `zfs` ([CORE-013](013-zfs-pool-health-integration.md)), and declared
wide events ([CORE-011](011-wire-protocol-v2.md) d6).

## Decision

1. **A built-in Integration, `security_watch`, off unless the host's config enables it.** It sits
   beside `zfs`, is read-only and declares no command of its own; reading state brings the read-only
   `security_watch_refresh`, as zfs gets `zfs_refresh`. Watchers are switches in its `[security_watch]`
   table, set by `init` or by hand.
2. **Every event carries a rating, 1 to 10, computed on the box.** 1 is passive and matters in
   volume; 5 is unusual; 7 needs a look; 10 means someone is in. The scale is part of the public
   protocol spec, so any dashboard reads it the same way and decides its own threshold.
3. **v1 is one watcher, `ssh_logins`, read from sshd's journal.** The agent user reads the journal
   through its group, never as root ([Rootless](../../../CONTEXT.md)).
4. **An accepted login rates 10, or 1 from an address in `known_ips`.** `ssh_login_accepted` carries
   the key fingerprint, the local user and the source address. It is still sent at 1.
5. **Failed attempts leave as an hourly count.** `ssh_logins` carries failed attempts, distinct
   sources, accepted logins and the five most-tried usernames. No attacker address leaves the box.
6. **`init` offers the session's own address as known**, one keypress, or non-interactively from a
   playbook step. It checks journal access and prints the one root command when the agent user
   lacks it; it never runs it.
7. **The agent ignores what its own user runs**, and a watched command's child of the login banner
   scripts. (Applies to decision 8; recorded here so it is not rediscovered.)
8. **Suspicious commands are a second watcher, not yet decided to build.** An operator lists commands
   with their own rating (`[[security_watch.suspicious_commands]]`). It is gated on a spike proving a
   rootless agent can read audit records; until then it does not exist (No dead knobs).
9. **An operator's own rules live in their playbooks, not in this repo.** The Integration ships the
   mechanism and no opinion about which commands are suspicious on whose box.
10. **It ships in 0.10.0.**

## Privacy

- **What data:** a source address, a key fingerprint and a local account name per accepted login;
  attempt counts and the five most-tried usernames per hour.
- **What purpose:** telling the operator whether a login was theirs, and how hard the box is probed.
- **What bound:** the agent stores nothing (Ship and forget); the control plane bounds the address
  with its existing source-address retention.
- **Who sees it:** the operator of the control plane the agent is enrolled with.

## Consequences

- A home address that rotates makes the operator's next login a 10. Accepted as the cost of an
  address list; a key-fingerprint list is the stronger identity if it proves noisy.
- Changing Caddy through its admin API runs no command, so a command watcher alone misses it. A
  config-drift watcher is the answer, a later decision.
- `cat /proc/cpuinfo` cannot be rated by its binary: `cat` is everywhere. Commands rate binaries
  (`nproc`, `uname`); the burst across them is the bot's signature, a later decision.

## Operability

Enabled from the written `init` alone; the one root step is printed, not remembered.
