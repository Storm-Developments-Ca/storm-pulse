---
adr:
  id: "CORE-017"
  title: "Every Garage job ends in a known outcome"
  status: "Accepted"
  date: "2026-12-13"
  authors:
    - "Maintainer (decisions)"
    - "Claude (draft)"
  tags: ["garage", "jobs", "wire-protocol", "reliability"]
---

# ADR: Every Garage job ends in a known outcome

**Tier: timeless.** Grilled 2026-12-12, read back and ruled 2026-12-13. Accepted by the maintainer (`31b8d25`); qualified 2026-12-13 in decisions 5 and 6. Verify against `stormpulse/commands/jobs.py`, `stormpulse/agent/reconnect.py`, `stormpulse/agent/register.py`, `stormpulse/agent/outbox.py`, `stormpulse/protocol/payloads.py` and `wire-contract.json`.

**Architectural Characteristics:**

- **Reliability.** A control plane that sends a Garage change always learns how it ended, so it never waits on a change forever and never guesses with a clock.
- **Simplicity, at decision 1.** One outcome type, owned by the job manager, instead of three files each knowing part of a job's life.
- **Compatibility, at decisions 3 and 8.** Out-of-tree handlers keep working unchanged; the contract moves once, by the rules of CORE-011.

## Context

Read at `e754976`. A queued job waits on the permit semaphore with no deadline (`commands/jobs.py:501-519`), and acceptance is unbounded (`:218`). `spec.timeout` binds only subprocess commands (`commands/registry.py:317`); a Garage job's only limit is 15 s per admin socket operation (`garage/admin_api.py:21`). The job manager lives one session: a disconnect cancels queued and running jobs alike and drops the manager (`agent/reconnect.py:204-206`), with no message (`commands/jobs.py:1-6`), while the admin call already in its thread finishes anyway and the handler's rollback never runs. A CreateKey that timed out may have created the key, yet reports `rollback_status=NOT_REQUIRED` (`garage/jobs/rotate_key.py:155-169`). The outbox has no queue and no retry (`agent/outbox.py:1-4`), and `command.result.ack` shares one empty payload with two other acks (`protocol/payloads.py:520-523`), so the `request_id` a control plane sends in it is never read. `register.in_flight` is sent empty, reserved for the day jobs outlive a session (`agent/register.py:88-90`). Nothing asks for an object's state by request.

So a control plane cannot tell "never ran" from "ran halfway" from "finished and the answer was lost". Holding a lock until an answer comes can hold it forever; releasing it on a timer lets a late job undo what came after.

## Decision

1. **One outcome type, owned by the job manager.** Every Garage job ends in exactly one of: **expired** (never ran), **confirmed** (its result), or **unknown** (it may have changed Garage; the result names the object and the step). Handlers return what they did and report object and step through their progress callback; the manager decides which outcome it is and sends it. The new type takes a name that does not clash with the existing `JobOutcome` (`commands/jobs.py:59-97`).

2. **A queued job expires 20 s after its envelope's signed timestamp.** The same clock the 60 s age check trusts (`auth.py:197-210`). The check runs after the permit is taken and before the first attempt, so an expired job is guaranteed never to run. It is answered with `command.cancelled`, reason `expired_in_queue`. The limit is a `CommandSpec` field (`queue_expiry_s`), set for `group="garage"`; other groups keep today's behaviour.

3. **The manager says when an attempt starts; silence proves nothing.** When an attempt takes its permit, the manager sends `command.progress` stage `starting`. A handler's own first `starting` is relabelled `running`, so in-tree and out-of-tree handlers keep working unedited and the SDK's rule becomes "may" (`sdk/declaration.py:101-103`). A control plane never reads a missing `starting` or a missing result as "never ran": a frame can be lost on a dying socket. Only the agent's word (decisions 2, 5) or a read (decision 6) says a job did not run.

4. **The declared timeout is a wall clock on each attempt.** Past it, the manager sends `command.result` with `success=false`, reason `OUTCOME_UNKNOWN`, `outcome="unknown"`, the object and the step reached, so a control plane that predates this ADR never reads it as success. It never reports `NOT_REQUIRED` cleanup. The attempt keeps its permit until the admin call in its thread returns (each call is bounded at 15 s), so the concurrency cap holds and rollback still runs; then the agent reads that one object (decision 6) and sends `command.settled` with what Garage holds. Every Garage write names its object from its own params, a bucket or key id; a create whose admin call timed out is unknown by the same rule, named by the key name it asked for. The read is what Garage held at that moment, never proof the write has finished: a state showing the change confirms it, one that does not leaves it unknown, never failed, since a call the agent gave up on can still land. Read-only jobs past their limit still report `failed`: they changed nothing. **Three jobs are exempt**, their run time on a large bucket never measured: `garage_bucket_clear` (600 s per batch), `garage_walk_bucket_stats` and `garage_bucket_cleanup_uploads` (120 s each). Each declared timeout stays a reference, as today, until a representative timed run on a large production-sized bucket sets its limit (`garage/commands/jobs.py`, `_UNCUT`).

5. **A disconnect no longer cancels a started job.** The manager outlives the session: a disconnect method, separate from shutdown, drops only jobs that have not taken a permit, and each dropped job is answered `command.cancelled`, reason `not_started`, through the pending list. Started jobs run to the end. Every terminal answer waits in a bounded pending list (at most 50, each kept at most 5 minutes) and is sent again after each reconnect until a `command.result.ack` names its `request_id`. The list lives in memory only, never on disk and never in a log: a result carrying a new key's secret exists there only until its ack or its 5 minutes. A control plane acks a result only after it has stored the result's effect, and acks every duplicate without applying it twice. At reconnect, `register.in_flight` lists the request ids of started jobs still running. A session-epoch fence replaces today's manager-identity check (`agent/dispatch.py:323-353`). Shutdown still cancels: a queued job with reason `shutdown`, a started Garage job reported `unknown`; a started job of any other group keeps `command.cancelled` `shutdown`, as before. Whatever the list cannot deliver (an agent restart, an overflow, an expiry, a lost `command.settled`) is settled by decision 6, never resent.

6. **A read settles what is unknown.** A read-only command, `garage_object_state`, returns one bucket's or one key's current Garage state, by id or by key name; a name returns every key that carries it. An unknown outcome is settled by reading, never by retrying: key create, rotate and provision make a new key on every call. A control plane reads only a request the agent has not listed in `register.in_flight`, so a read never races a job the agent still runs. Absence from `in_flight` permits a read; it does not prove the job never ran, nor that a Garage request it sent cannot still land, so the object's ordinary reconcile keeps correcting it after the read. When a name matches more than one key, every match is returned as an ambiguous candidate, never as the operation's key: a control plane never guesses which credential is whose.

7. **Deletes, CORS and the age check keep their guarantees.** A delete still treats 404 as done (`garage/jobs/delete_key.py:88-93`), CORS set stays compare-and-swap, nonces stay on disk (`auth.py:117-125`, `NonceStore`).

8. **The contract moves once, by CORE-011.** New: the `expired_in_queue` and `not_started` reasons, `OUTCOME_UNKNOWN`, the result's `outcome`, `object` and `step`, a `CommandResultAckPayload` carrying `request_id` (the other two acks keep `AckPayload`), `command.settled`, filled `in_flight`, and the `garage_object_state` command. The control plane takes the new pin first and keeps today's as its previous (CORE-011 d1); nodes move one at a time (d12). A new agent never meets a control plane without the new pin: the control plane pauses commands for a contract it does not serve. The mixed-version handshake tests (an agent on the previous contract against the new pin) stay mandatory in CI.

## Alternatives turned down

- **Release a lock on a timer.** A late job then lands after the next change. The maintainer will not ship a known race to ship sooner.
- **A disconnect cancels and reports unknown.** Every network blip becomes a read and a slower answer.
- **The control plane signs a start-by time per command.** More flexible, but a field on every command; 20 s fits every Garage job sent today.
- **Unknown only, the control plane always reads.** Correct, but a second round trip on every timeout the agent could answer itself.
- **A lost create is deleted automatically.** It would add a destructive write path to settle a lost answer; the control plane keeps the key accounted for and offers a rotate instead.

## Privacy

No new personal information. `object` is a Garage bucket id, key id or key name the control plane already sent. The pending list holds answers the agent already sends, in memory only, at most 5 minutes.

## Consequences

- A control plane can hold an object until its outcome is known, and the hold always ends: expired, not started, confirmed, or unknown then settled by the agent or by a read.
- The pending list costs at most 50 answers of memory.
- A disconnect mid-job now completes the change instead of half-completing it.
- Residual, carried as its own issue: a purge-mode bucket clear deletes its temporary key in a `finally` (`garage/jobs/clear_bucket.py:218-220`), so only an agent crash, or a mint call that timed out before an id came back, can leave that key behind. It never leaves the node.

## Operability

Drill from this file alone: send a Garage command to an agent whose permits are all held for 25 s and see `expired_in_queue` and no Garage change; cut the socket while a job is queued and see `not_started` after the reconnect; cut it after `starting` and see `in_flight` name the job, then its result arrive; set a 1 s timeout on a slow job and see `unknown`, then `command.settled`.
